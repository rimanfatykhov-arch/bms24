<?php
namespace local_kbacompany;

defined('MOODLE_INTERNAL') || die();

global $CFG;
require_once($CFG->dirroot . '/local/kbacompany/tests/fixtures/office_incoming_hook_lock_factory.php');

use core_privacy\local\request\approved_contextlist;
use local_kbacompany\local\access_role_service;
use local_kbacompany\local\identity_registry;
use local_kbacompany\local\membership_access_service;
use local_kbacompany\local\office_incoming_service as incoming;
use local_kbacompany\local\office_incoming_ui_service as ui;
use local_kbacompany\local\office_upload;
use local_kbacompany\local\office_workspace_service;
use local_kbacompany\privacy\provider;
use local_kbacorporate\local\repository;

/**
 * DOC-W3 incoming register: regressions for the six Codex findings on PR #196. Synthetic data only.
 *   p.1 rights revoked while a write waits for the card or series lock      -> test_p1_*
 *       and a role assignment or grant revoked between the re-check and the write (company ACL lock)
 *   p.2 a failed save must not re-send stale fields with a fresh lockversion -> test_p2_*
 *   p.3 a registered card must keep a valid date of receipt                  -> test_p3_*
 *   p.4 both date fields are calendars on the new, edit and correct forms    -> test_p4_*
 *   p.5 anonymisation with an identical create key keeps create_uix          -> test_p5_*
 *   p.6 anonymisation clears the uploader of originals and attachments       -> test_p6_*
 */
final class office_incoming_regression_test extends \advanced_testcase {
    protected function tearDown(): void {
        \local_kbacompany_office_incoming_hook_lock_factory::$hooks = [];
        \local_kbacompany_office_incoming_hook_lock_factory::$acquired = [];
        \local_kbacompany_office_incoming_hook_lock_factory::$refused = [];
        \local_kbacompany_office_incoming_hook_lock_factory::$maxtimeout = null;
        parent::tearDown();
    }

    // ---------------------------------------------------------------- fixtures

    private function company(string $name): array {
        $companyid = repository::save_company((object)['name' => $name, 'active' => 1]);
        return ['id' => $companyid, 'uuid' => identity_registry::company_uuid($companyid)];
    }

    private function member(array $company): \stdClass {
        global $DB;
        $user = $this->getDataGenerator()->create_user();
        $DB->insert_record('local_kbacorp_member', (object)[
            'companyid' => $company['id'], 'userid' => $user->id, 'membertype' => 'employee',
            'isemployee' => 1, 'ismanager' => 0, 'isdepartmentmanager' => 0, 'ishr' => 0,
        ]);
        $DB->insert_record('local_kbacompany_member', (object)[
            'uuid' => \core\uuid::generate(), 'companyuuid' => $company['uuid'], 'userid' => $user->id,
            'membertype' => 'employee', 'isemployee' => 1, 'ismanager' => 0, 'active' => 1,
        ]);
        return $user;
    }

    private function role(array $company, int $admin, string $right): int {
        $roleid = access_role_service::create_role($company['uuid'], $admin, 'Incoming regression ' . $right, '');
        access_role_service::set_grant($company['uuid'], $admin, $roleid, 'office_incoming', $right, true);
        return $roleid;
    }

    /** A new company member holding the given company role. */
    private function holder(array $s, int $roleid): int {
        $user = $this->member($s['a']);
        access_role_service::assign($s['a']['uuid'], $s['admin'], $roleid, (int)$user->id, true);
        return (int)$user->id;
    }

    private function data(string $subject, array $extra = []): array {
        return $extra + ['subject' => $subject, 'correspondent' => 'Synthetic Sender LLC', 'externalnumber' => '17/4',
            'externaldate' => '2026-11-20', 'receivedon' => date('Y-m-d', time() - DAYSECS), 'channel' => 'post',
            'summary' => 'Synthetic letter'];
    }

    private function scenario(): array {
        $this->resetAfterTest();
        $this->setAdminUser();
        set_config(office_workspace_service::SETTING, 1, 'local_kbacompany');
        set_config(incoming::SETTING, 1, 'local_kbacompany');
        $admin = (int)get_admin()->id;
        $a = $this->company('Incoming regression A');
        $s = ['admin' => $admin, 'a' => $a];
        $s['registrar'] = $this->role($a, $admin, 'register');
        $s['author'] = $this->role($a, $admin, 'create');
        $s['ra'] = $this->holder($s, $s['registrar']);
        $s['aa'] = $this->holder($s, $s['author']);
        $s['ca'] = $this->holder($s, $s['author']);
        return $s;
    }

    private function upload(string $name): array {
        $path = make_request_directory() . '/' . $name;
        file_put_contents($path, "%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n" . $name . random_string(8));
        return office_upload::inspect(['name' => $name, 'tmp_name' => $path, 'size' => filesize($path),
            'error' => UPLOAD_ERR_OK, 'type' => 'application/pdf'], true);
    }

    private function expect_error(string $code, callable $callback): void {
        try {
            $callback();
            $this->fail('Expected ' . $code);
        } catch (\moodle_exception $e) {
            $this->assertSame($code, $e->errorcode);
        }
    }

    /** Any refusal; returns the error code (used where membership revocation is reported by the company context). */
    private function expect_refusal(callable $callback): string {
        try {
            $callback();
        } catch (\moodle_exception $e) {
            return (string)$e->errorcode;
        }
        $this->fail('The write must be refused.');
        return '';
    }

    /** Make the next acquisition of a lock whose key starts with $prefix run $hook right after the wait. */
    private function hook(string $prefix, callable $hook): void {
        global $CFG;
        $CFG->lock_factory = 'local_kbacompany_office_incoming_hook_lock_factory';
        \local_kbacompany_office_incoming_hook_lock_factory::$hooks = [$prefix => $hook];
        \local_kbacompany_office_incoming_hook_lock_factory::$acquired = [];
    }

    private function assert_hook_fired(string $prefix): void {
        $this->assertSame([], \local_kbacompany_office_incoming_hook_lock_factory::$hooks, 'The revocation hook did not run.');
        $hit = array_filter(\local_kbacompany_office_incoming_hook_lock_factory::$acquired, static function($key) use ($prefix) {
            return strpos($key, $prefix) === 0;
        });
        $this->assertNotEmpty($hit);
    }

    private function unhook(): void {
        global $CFG;
        unset($CFG->lock_factory);
        \local_kbacompany_office_incoming_hook_lock_factory::$hooks = [];
    }

    /** Everything a refused write must leave unchanged. */
    private function snapshot(string $c, ?string $uuid = null): array {
        global $DB;
        $out = [
            'cards' => $DB->count_records('local_kbacompany_offrec', ['companyuuid' => $c]),
            'series' => $DB->get_records_menu('local_kbacompany_offseries', ['companyuuid' => $c], 'period ASC', 'period, lastseq'),
            'files' => $DB->count_records_select('files', "component = 'local_kbacompany' AND filearea IN
                ('office_original', 'office_attachment') AND filename <> '.'"),
            'journal' => $DB->count_records_select('local_kbacompany_aclog', 'companyuuid = :c AND ' .
                $DB->sql_like('action', ':a'), ['c' => $c, 'a' => 'offin\_%']),
        ];
        if ($uuid !== null) {
            $out['card'] = (array)$DB->get_record('local_kbacompany_offrec', ['companyuuid' => $c, 'uuid' => $uuid], '*', MUST_EXIST);
            $out['revisions'] = $DB->count_records('local_kbacompany_offrev', ['companyuuid' => $c, 'recorduuid' => $uuid]);
        }
        return $out;
    }

    private function reopen(string $c, int $user, int $admin): void {
        global $DB;
        membership_access_service::change($c, $user, $admin, true);
        if (!$DB->record_exists('local_kbacompany_member', ['companyuuid' => $c, 'userid' => $user, 'active' => 1])) {
            $DB->insert_record('local_kbacompany_member', (object)['uuid' => \core\uuid::generate(), 'companyuuid' => $c,
                'userid' => $user, 'membertype' => 'employee', 'isemployee' => 1, 'ismanager' => 0, 'active' => 1]);
        }
    }

    private function xpath(string $html): \DOMXPath {
        $doc = new \DOMDocument();
        libxml_use_internal_errors(true);
        $doc->loadHTML('<?xml encoding="utf-8"?>' . $html);
        libxml_clear_errors();
        return new \DOMXPath($doc);
    }

    private function attr(\DOMXPath $x, string $query, string $attr): ?string {
        $nodes = $x->query($query);
        if (!$nodes || $nodes->length !== 1) { return null; }
        $node = $nodes->item(0);
        return $node->hasAttribute($attr) ? $node->getAttribute($attr) : null;
    }

    private function forget(int $userid): void {
        provider::delete_data_for_user(new approved_contextlist(\core_user::get_user($userid, '*', MUST_EXIST),
            'local_kbacompany', [\context_system::instance()->id]));
    }

    private function today(int $days = 0): string {
        return (new \DateTimeImmutable('now', \core_date::get_server_timezone_object()))
            ->modify(($days >= 0 ? '+' : '') . $days . ' day')->format('Y-m-d');
    }

    // ---------------------------------------------------------------- p.1

    public function test_p1_role_revoked_while_waiting_for_series_lock_issues_no_number(): void {
        $s = $this->scenario();
        $c = $s['a']['uuid'];
        $uuid = incoming::create($c, $s['aa'], \core\uuid::generate(), $this->data('Waiting for the series'));
        $before = $this->snapshot($c, $uuid);
        $this->hook('officein:series:', function() use ($s, $c) {
            access_role_service::assign($c, $s['admin'], $s['registrar'], $s['ra'], false);
        });
        $this->expect_error('officein_err_denied', function() use ($s, $c, $uuid) {
            incoming::register($c, $s['ra'], $uuid, 0, \core\uuid::generate());
        });
        $this->assert_hook_fired('officein:series:');
        $this->assertSame($before, $this->snapshot($c, $uuid), 'No number, series move, card change or journal entry.');

        // Positive control: with the right restored the same request registers and gets the first number.
        $this->unhook();
        access_role_service::assign($c, $s['admin'], $s['registrar'], $s['ra'], true);
        $year = (new \DateTimeImmutable('now', \core_date::get_server_timezone_object()))->format('Y');
        $this->assertSame('Вх-' . $year . '/0001', incoming::register($c, $s['ra'], $uuid, 0, \core\uuid::generate())['number']);
    }

    public function test_p1_role_revoked_while_waiting_for_card_lock_blocks_every_write(): void {
        $s = $this->scenario();
        $c = $s['a']['uuid'];
        $ops = [
            'save' => function(string $uuid) use ($c, $s) {
                incoming::save($c, $s['aa'], $uuid, 0, $this->data('Changed after revocation'));
            },
            'cancel' => function(string $uuid) use ($c, $s) {
                incoming::cancel($c, $s['aa'], $uuid, 0, '');
            },
            'add_file' => function(string $uuid) use ($c, $s) {
                incoming::add_file($c, $s['aa'], $uuid, 0, 'original', $this->upload('late.pdf'));
            },
        ];
        foreach ($ops as $name => $op) {
            $uuid = incoming::create($c, $s['aa'], \core\uuid::generate(), $this->data('Role revoked ' . $name));
            $before = $this->snapshot($c, $uuid);
            $this->hook('officein:rec:', function() use ($s, $c) {
                access_role_service::assign($c, $s['admin'], $s['author'], $s['aa'], false);
            });
            $this->expect_error('officein_err_notfound', function() use ($op, $uuid) { $op($uuid); });
            $this->assert_hook_fired('officein:rec:');
            $this->assertSame($before, $this->snapshot($c, $uuid), $name . ' wrote after the role was revoked.');
            $this->unhook();
            access_role_service::assign($c, $s['admin'], $s['author'], $s['aa'], true);
            $op($uuid);   // Positive control: the same write succeeds with the right in place.
        }
        $this->hook('officein:create:', function() use ($s, $c) {
            access_role_service::assign($c, $s['admin'], $s['author'], $s['aa'], false);
        });
        $before = $this->snapshot($c);
        $this->expect_error('officein_err_denied', function() use ($s, $c) {
            incoming::create($c, $s['aa'], \core\uuid::generate(), $this->data('Create after revocation'));
        });
        $this->assert_hook_fired('officein:create:');
        $this->assertSame($before, $this->snapshot($c));
    }

    public function test_p1_membership_revoked_while_waiting_blocks_create_save_cancel_file_and_register(): void {
        $s = $this->scenario();
        $c = $s['a']['uuid'];
        $cases = [
            ['officein:create:', 'author', null, function(int $u, ?string $uuid) use ($c) {
                incoming::create($c, $u, \core\uuid::generate(), $this->data('Create by a revoked member'));
            }],
            ['officein:rec:', 'author', 'own', function(int $u, ?string $uuid) use ($c) {
                incoming::save($c, $u, $uuid, 0, $this->data('Save by a revoked member'));
            }],
            ['officein:rec:', 'author', 'own', function(int $u, ?string $uuid) use ($c) {
                incoming::cancel($c, $u, $uuid, 0, '');
            }],
            ['officein:rec:', 'author', 'own', function(int $u, ?string $uuid) use ($c) {
                incoming::add_file($c, $u, $uuid, 0, 'attachment', $this->upload('revoked.pdf'));
            }],
            ['officein:series:', 'registrar', 'other', function(int $u, ?string $uuid) use ($c) {
                incoming::register($c, $u, $uuid, 0, \core\uuid::generate());
            }],
        ];
        foreach ($cases as $i => [$prefix, $role, $card, $op]) {
            $user = $this->holder($s, $s[$role]);
            $uuid = $card === null ? null : incoming::create($c, $card === 'own' ? $user : $s['aa'], \core\uuid::generate(),
                $this->data('Membership case ' . $i));
            $before = $this->snapshot($c, $uuid);
            $this->hook($prefix, function() use ($s, $c, $user) {
                membership_access_service::change($c, $user, $s['admin']);
            });
            $code = $this->expect_refusal(function() use ($op, $user, $uuid) { $op($user, $uuid); });
            $this->assertNotSame('', $code);
            $this->assert_hook_fired($prefix);
            $this->assertSame($before, $this->snapshot($c, $uuid), 'Case ' . $i . ' wrote after the membership was revoked.');
            $this->unhook();
            $this->reopen($c, $user, $s['admin']);
            $op($user, $uuid);   // Positive control.
        }
    }

    /**
     * The four combinations of the clarified p.1: a revocation by access_role_service::assign(false) or
     * ::set_grant(false), against a registration (registrar right) and a draft save (author right).
     */
    private function acl_cases(array $s): array {
        $c = $s['a']['uuid'];
        $cases = [];
        foreach (['assign', 'set_grant'] as $kind) {
            foreach (['register', 'save'] as $op) {
                $user = $op === 'register' ? $s['ra'] : $s['aa'];
                $role = $op === 'register' ? $s['registrar'] : $s['author'];
                $right = $op === 'register' ? 'register' : 'create';
                $set = static function(bool $on) use ($kind, $c, $s, $role, $user, $right) {
                    if ($kind === 'assign') {
                        access_role_service::assign($c, $s['admin'], $role, $user, $on);
                    } else {
                        access_role_service::set_grant($c, $s['admin'], $role, 'office_incoming', $right, $on);
                    }
                };
                $write = function(string $uuid) use ($op, $c, $s, $user) {
                    return $op === 'register' ? incoming::register($c, $user, $uuid, 0, \core\uuid::generate())
                        : incoming::save($c, $user, $uuid, 0, $this->data('Saved under the ACL lock'));
                };
                $cases[$kind . '/' . $op] = [$set, $write, $user, $right,
                    $op === 'register' ? 'officein_err_denied' : 'officein_err_notfound'];
            }
        }
        return $cases;
    }

    public function test_p1_role_or_grant_revocation_during_the_write_waits_until_it_has_committed(): void {
        global $DB;
        $s = $this->scenario();
        $c = $s['a']['uuid'];
        $key = access_role_service::acl_lock_key($c);
        foreach ($this->acl_cases($s) as $name => [$set, $write, $user, $right]) {
            $uuid = incoming::create($c, $s['aa'], \core\uuid::generate(), $this->data('ACL wait ' . $name));
            $acl = [$DB->count_records('local_kbacompany_aclassign', ['companyuuid' => $c]),
                $DB->count_records('local_kbacompany_aclgrant', ['companyuuid' => $c])];
            $attempt = ['code' => null];
            \local_kbacompany_office_incoming_hook_lock_factory::$maxtimeout = 1;
            // Runs right after the write took the company ACL lock: the lock is held from before the re-check of
            // rights until commit, so this is the window between rights() and the write.
            $this->hook('acl:', function() use ($set, &$attempt) {
                try {
                    $set(false);
                    $attempt['code'] = 'completed';
                } catch (\moodle_exception $e) {
                    $attempt['code'] = $e->errorcode;
                }
            });
            $result = $write($uuid);
            $this->assert_hook_fired('acl:');
            $this->assertSame('officein_err_acllock', $attempt['code'], $name . ': the revocation must wait for the write.');
            $this->assertContains($key, \local_kbacompany_office_incoming_hook_lock_factory::$refused);
            $this->assertSame($acl, [$DB->count_records('local_kbacompany_aclassign', ['companyuuid' => $c]),
                $DB->count_records('local_kbacompany_aclgrant', ['companyuuid' => $c])], $name . ': no partial revocation.');
            $this->assertTrue(is_array($result) ? isset($result['number']) : $result === 2, $name . ': the write committed.');
            // Once the write has committed the revocation goes through and takes effect.
            $this->unhook();
            \local_kbacompany_office_incoming_hook_lock_factory::$maxtimeout = null;
            $set(false);
            $this->assertFalse(incoming::rights($c, $user)[$right], $name);
            $set(true);
        }
    }

    public function test_p1_role_or_grant_revoked_just_before_the_acl_lock_excludes_the_write(): void {
        $s = $this->scenario();
        $c = $s['a']['uuid'];
        foreach ($this->acl_cases($s) as $name => [$set, $write, $user, $right, $code]) {
            $uuid = incoming::create($c, $s['aa'], \core\uuid::generate(), $this->data('ACL before ' . $name));
            $before = $this->snapshot($c, $uuid);
            // The membership lock is the last wait before the ACL lock and the re-check.
            $this->hook('member:', function() use ($set) { $set(false); });
            $this->expect_error($code, function() use ($write, $uuid) { $write($uuid); });
            $this->assert_hook_fired('member:');
            $this->assertSame($before, $this->snapshot($c, $uuid), $name . ': a completed revocation must exclude the write.');
            $this->unhook();
            $set(true);
            $write($uuid);   // Positive control.
        }
    }

    // ---------------------------------------------------------------- p.2

    public function test_p2_resending_a_failed_save_after_a_conflict_is_a_conflict_again(): void {
        global $DB;
        $s = $this->scenario();
        $c = $s['a']['uuid'];
        $uuid = incoming::create($c, $s['aa'], \core\uuid::generate(), $this->data('Shared draft'));
        // B (the registrar) saves first; A still edits version 0.
        incoming::save($c, $s['ra'], $uuid, 0, $this->data('Edit by B'));
        $stale = $this->data('Edit by A');
        $this->expect_error('officein_err_conflict', function() use ($s, $c, $uuid, $stale) {
            incoming::save($c, $s['aa'], $uuid, 0, $stale);
        });
        // The controller re-renders the card with A's values and the version A edited (office_incoming.php).
        $model = incoming::card($c, $s['aa'], $uuid);
        $html = ui::card_page($c, incoming::record_id($c, $s['aa'], $uuid), $model, \core\uuid::generate(),
            'conflict', $stale + ['reason' => ''], 0);
        $x = $this->xpath($html);
        $form = '//form[@data-officein-form="save"]';
        $this->assertSame('0', $this->attr($x, $form . '//input[@name="lockversion"]', 'value'),
            'The re-rendered form must keep the stale version, not the fresh one.');
        $this->assertSame('Edit by A', $this->attr($x, $form . '//input[@name="subject"]', 'value'));
        $this->assertSame(1, $x->query($form . '//*[@data-officein-stale]')->length);
        $this->assertSame(1, $x->query($form . '//a[@data-officein-reload]')->length);
        // Re-sending exactly what the form now holds is refused again; B's edit stays.
        $resend = (int)$this->attr($x, $form . '//input[@name="lockversion"]', 'value');
        $this->expect_error('officein_err_conflict', function() use ($s, $c, $uuid, $stale, $resend) {
            incoming::save($c, $s['aa'], $uuid, $resend, $stale);
        });
        $card = incoming::card($c, $s['ra'], $uuid);
        $this->assertSame('Edit by B', $card['data']['subject']);
        $this->assertSame(2, $DB->count_records('local_kbacompany_offrev', ['companyuuid' => $c, 'recorduuid' => $uuid]));
        // After "open the current version" the form carries the fresh version and no warning.
        $fresh = $this->xpath(ui::card_page($c, incoming::record_id($c, $s['aa'], $uuid), incoming::card($c, $s['aa'], $uuid),
            \core\uuid::generate(), null, null));
        $this->assertSame((string)$card['lockversion'], $this->attr($fresh, $form . '//input[@name="lockversion"]', 'value'));
        $this->assertSame(0, $fresh->query($form . '//*[@data-officein-stale]')->length);
        $this->assertSame('Edit by B', $this->attr($fresh, $form . '//input[@name="subject"]', 'value'));
        // A failed save that was not a conflict keeps the current version (the user just fixes the input).
        $same = $this->xpath(ui::card_page($c, incoming::record_id($c, $s['aa'], $uuid), incoming::card($c, $s['aa'], $uuid),
            \core\uuid::generate(), 'subject', $this->data('') + ['reason' => ''], (int)$card['lockversion']));
        $this->assertSame(0, $same->query($form . '//*[@data-officein-stale]')->length);
    }

    // ---------------------------------------------------------------- p.3

    public function test_p3_registered_card_keeps_a_valid_date_of_receipt(): void {
        global $DB;
        $s = $this->scenario();
        $c = $s['a']['uuid'];
        $uuid = incoming::create($c, $s['aa'], \core\uuid::generate(), $this->data('Registered letter'));
        incoming::register($c, $s['ra'], $uuid, 0, \core\uuid::generate());
        $lock = incoming::card($c, $s['ra'], $uuid)['lockversion'];
        $before = $this->snapshot($c, $uuid);
        $this->expect_error('officein_err_receivedonkept', function() use ($s, $c, $uuid, $lock) {
            incoming::save($c, $s['ra'], $uuid, $lock, $this->data('Registered letter', ['receivedon' => '']), 'Remove the date');
        });
        $this->expect_error('officein_err_futuredate', function() use ($s, $c, $uuid, $lock) {
            incoming::save($c, $s['ra'], $uuid, $lock, $this->data('Registered letter', ['receivedon' => $this->today(2)]),
                'Future date');
        });
        $this->assertSame($before, $this->snapshot($c, $uuid), 'A refused correction must not change the card or journal.');
        // A valid correction of the date with a reason works.
        $date = $this->today(-3);
        $this->assertSame(2, incoming::save($c, $s['ra'], $uuid, $lock, $this->data('Registered letter', ['receivedon' => $date]),
            'Wrong date of receipt'));
        $card = incoming::card($c, $s['ra'], $uuid);
        $this->assertSame($date, $card['data']['receivedon']);
        $this->assertSame($date, (string)$DB->get_field('local_kbacompany_offrec', 'receivedon', ['uuid' => $uuid]));
        $this->assertSame('corrected', end($card['journal'])['action']);
        // A draft may still be saved without a date (it is required only for registration).
        $draft = incoming::create($c, $s['aa'], \core\uuid::generate(), $this->data('Draft', ['receivedon' => '']));
        $this->assertSame(2, incoming::save($c, $s['aa'], $draft, 0, $this->data('Draft v2', ['receivedon' => ''])));
        $this->expect_error('officein_err_receivedonrequired', function() use ($s, $c, $draft) {
            incoming::register($c, $s['ra'], $draft, 1, \core\uuid::generate());
        });
    }

    // ---------------------------------------------------------------- p.4

    public function test_p4_both_date_fields_are_calendars_on_new_edit_and_correct_forms(): void {
        $s = $this->scenario();
        $c = $s['a']['uuid'];
        $today = $this->today();
        $draft = incoming::create($c, $s['aa'], \core\uuid::generate(), $this->data('Calendar draft'));
        $registered = incoming::create($c, $s['aa'], \core\uuid::generate(), $this->data('Calendar registered'));
        incoming::register($c, $s['ra'], $registered, 0, \core\uuid::generate());
        $pages = [
            'new' => [ui::new_page($c, \core\uuid::generate(), ['channel' => 'post', 'receivedon' => $today], null), 'create', false],
            'edit' => [ui::card_page($c, incoming::record_id($c, $s['aa'], $draft), incoming::card($c, $s['aa'], $draft),
                \core\uuid::generate(), null, null), 'save', false],
            'correct' => [ui::card_page($c, incoming::record_id($c, $s['ra'], $registered),
                incoming::card($c, $s['ra'], $registered), \core\uuid::generate(), null, null), 'save', true],
        ];
        foreach ($pages as $name => [$html, $form, $required]) {
            $x = $this->xpath($html);
            $f = '//form[@data-officein-form="' . $form . '"]';
            $this->assertSame('date', $this->attr($x, $f . '//input[@name="externaldate"]', 'type'), $name . ': externaldate');
            $this->assertSame('date', $this->attr($x, $f . '//input[@name="receivedon"]', 'type'), $name . ': receivedon');
            $this->assertSame($today, $this->attr($x, $f . '//input[@name="receivedon"]', 'max'), $name . ': max = server today');
            $this->assertSame($required ? 'required' : null, $this->attr($x, $f . '//input[@name="receivedon"]', 'required'),
                $name . ': receivedon required only on the correction form');
            $this->assertSame('text', $this->attr($x, $f . '//input[@name="subject"]', 'type'), $name . ': subject stays text');
        }
    }

    // ---------------------------------------------------------------- p.5

    public function test_p5_anonymisation_with_an_identical_create_key_keeps_both_cards(): void {
        global $DB;
        $s = $this->scenario();
        $c = $s['a']['uuid'];
        $key = \core\uuid::generate();
        $first = incoming::create($c, $s['aa'], $key, $this->data('Same key, author A'));
        $second = incoming::create($c, $s['ca'], $key, $this->data('Same key, author C'));
        $this->assertNotSame($first, $second);
        $number = incoming::register($c, $s['ra'], $first, 0, \core\uuid::generate())['number'];
        $revisions = $DB->count_records('local_kbacompany_offrev', ['companyuuid' => $c]);
        $journal = $DB->count_records('local_kbacompany_aclog', ['companyuuid' => $c, 'objectuuid' => $first]);

        $this->forget($s['aa']);
        $this->forget($s['ca']);
        $this->forget($s['aa']);   // Repeated erasure is a no-op.
        $rows = $DB->get_records_list('local_kbacompany_offrec', 'uuid', [$first, $second], '', 'uuid, createdby, createkey, regnumber');
        $this->assertCount(2, $rows);
        $this->assertSame(0, (int)$rows[$first]->createdby);
        $this->assertSame(0, (int)$rows[$second]->createdby);
        $this->assertNotSame($rows[$first]->createkey, $rows[$second]->createkey);
        $this->assertNotContains($key, [$rows[$first]->createkey, $rows[$second]->createkey]);
        $this->assertSame($number, $rows[$first]->regnumber);
        $this->assertSame($revisions, $DB->count_records('local_kbacompany_offrev', ['companyuuid' => $c]));
        $this->assertSame($journal, $DB->count_records('local_kbacompany_aclog', ['companyuuid' => $c, 'objectuuid' => $first]));

        // Mass erasure: two more authors with one identical key, twice.
        $key2 = \core\uuid::generate();
        $u1 = $this->holder($s, $s['author']);
        $u2 = $this->holder($s, $s['author']);
        incoming::create($c, $u1, $key2, $this->data('Mass, author 1'));
        incoming::create($c, $u2, $key2, $this->data('Mass, author 2'));
        provider::delete_data_for_all_users_in_context(\context_system::instance());
        provider::delete_data_for_all_users_in_context(\context_system::instance());
        $this->assertSame(4, $DB->count_records('local_kbacompany_offrec', ['companyuuid' => $c, 'createdby' => 0]));
        $this->assertSame(4, (int)$DB->count_records_sql('SELECT COUNT(DISTINCT createkey) FROM {local_kbacompany_offrec}
            WHERE companyuuid = :c', ['c' => $c]));
        $this->assertSame($number, (string)$DB->get_field('local_kbacompany_offrec', 'regnumber', ['uuid' => $first]));
    }

    // ---------------------------------------------------------------- p.6

    public function test_p6_anonymisation_clears_the_uploader_of_originals_and_attachments(): void {
        global $DB;
        $s = $this->scenario();
        $c = $s['a']['uuid'];
        $uploader = $this->holder($s, $s['registrar']);   // a second registrar who only uploads an attachment
        $uuid = incoming::create($c, $s['aa'], \core\uuid::generate(), $this->data('With files'));
        incoming::add_file($c, $s['aa'], $uuid, 0, 'original', $this->upload('original.pdf'));
        $number = incoming::register($c, $s['ra'], $uuid, 1, \core\uuid::generate())['number'];
        incoming::add_file($c, $s['ra'], $uuid, 2, 'attachment', $this->upload('by-registrar.pdf'));
        incoming::add_file($c, $uploader, $uuid, 3, 'attachment', $this->upload('by-uploader.pdf'));
        $id = incoming::record_id($c, $s['ra'], $uuid);
        $files = function() use ($DB, $id) {
            return $DB->get_records_select_menu('files', "component = 'local_kbacompany' AND itemid = :id AND filename <> '.'
                AND filearea IN ('office_original', 'office_attachment')", ['id' => $id], 'filename ASC', 'filename, userid');
        };
        $hashes = $DB->get_records_select_menu('files', "component = 'local_kbacompany' AND itemid = :id AND filename <> '.'
            AND filearea IN ('office_original', 'office_attachment')", ['id' => $id], 'filename ASC', 'filename, contenthash');
        $this->assertEquals(['by-registrar.pdf' => $s['ra'], 'by-uploader.pdf' => $uploader, 'original.pdf' => $s['aa']], $files());
        $this->assertContains((int)\context_system::instance()->id,
            array_map('intval', provider::get_contexts_for_userid($uploader)->get_contextids()));

        $this->forget($s['aa']);
        $this->assertEquals(['by-registrar.pdf' => $s['ra'], 'by-uploader.pdf' => $uploader, 'original.pdf' => null], $files());
        $this->forget($uploader);
        $this->assertEquals(['by-registrar.pdf' => $s['ra'], 'by-uploader.pdf' => null, 'original.pdf' => null], $files());
        $card = incoming::card($c, $s['ra'], $uuid);
        $this->assertSame([$s['ra'], 0], array_column($card['attachments'], 'userid'));
        $this->assertArrayNotHasKey($uploader, $card['people']);
        $this->assertArrayNotHasKey($s['aa'], $card['people']);
        $this->assertSame($number, $card['regnumber']);
        // The authorised registrar still downloads the same bytes.
        $file = incoming::file_for_download($c, $s['ra'], 'office_original', $id, $card['original']['sha256'],
            $card['original']['filename']);
        $this->assertSame($card['original']['sha256'], hash('sha256', $file->get_content()));

        provider::delete_data_for_all_users_in_context(\context_system::instance());
        $this->assertEquals(['by-registrar.pdf' => null, 'by-uploader.pdf' => null, 'original.pdf' => null], $files());
        $this->assertSame(0, $DB->count_records_select('files', "component = 'local_kbacompany' AND userid IS NOT NULL
            AND filearea IN ('office_original', 'office_attachment')"));
        $this->assertSame($hashes, $DB->get_records_select_menu('files', "component = 'local_kbacompany' AND itemid = :id
            AND filename <> '.' AND filearea IN ('office_original', 'office_attachment')", ['id' => $id], 'filename ASC',
            'filename, contenthash'));
        $this->assertSame($number, (string)$DB->get_field('local_kbacompany_offrec', 'regnumber', ['uuid' => $uuid]));
    }
}
