<?php
namespace local_kbacompany;

defined('MOODLE_INTERNAL') || die();

use local_kbacompany\local\access_role_service;
use local_kbacompany\local\company_registry_service;
use local_kbacompany\local\employee_service;
use local_kbacorporate\local\repository;

/** Authorization of employee profile fields. */
final class employee_email_guard_test extends \advanced_testcase {
    /** One company with an HR actor and a colleague, neither of them a site administrator. */
    private function fixture(): array {
        global $DB, $USER;
        $this->resetAfterTest();
        $this->setAdminUser();
        $adminid = (int)$USER->id;
        $context = \context_system::instance();
        $roleid = create_role('Email guard HR', 'emailguardhr', 'Isolated acceptance fixture');
        assign_capability('local/kbacompany:viewowncompany', CAP_ALLOW, $roleid, $context->id);
        assign_capability('local/kbacompany:manageorganization', CAP_ALLOW, $roleid, $context->id);
        assign_capability('local/kbacompany:viewallcompanies', CAP_PROHIBIT, $roleid, $context->id);
        $legacy = (object)['name' => 'Email guard company', 'active' => 1];
        $legacy->id = repository::save_company($legacy);
        $company = company_registry_service::adopt_legacy($legacy, $adminid);
        $users = [];
        foreach (['hr' => 1, 'colleague' => 0] as $key => $ishr) {
            $user = $this->getDataGenerator()->create_user(['email' => $key . '@example.com']);
            role_assign($roleid, $user->id, $context->id);
            $DB->insert_record('local_kbacorp_member', (object)[
                'companyid' => $legacy->id, 'userid' => $user->id,
                'membertype' => 'employee', 'isemployee' => 1, 'ismanager' => 0,
                'isdepartmentmanager' => 0, 'ishr' => $ishr,
                'timecreated' => time(), 'timemodified' => time(),
            ]);
            $DB->insert_record('local_kbacompany_member', (object)[
                'uuid' => sprintf('49000000-0000-4000-8000-%012d', count($users) + 1),
                'companyuuid' => $company->uuid, 'userid' => $user->id,
                'membertype' => 'employee', 'isemployee' => 1, 'ishr' => $ishr,
                'active' => 1, 'timecreated' => time(), 'timemodified' => time(),
            ]);
            $users[$key] = $user;
        }
        return [(string)$company->uuid, $users['hr'], $users['colleague'], $adminid];
    }

    private function data(\stdClass $user, string $email): array {
        return ['firstname' => 'Changed', 'lastname' => $user->lastname, 'email' => $email, 'phone' => ''];
    }

    public function test_company_role_cannot_change_another_email(): void {
        global $DB;
        [$uuid, $hr, $colleague] = $this->fixture();
        $this->setUser($hr);
        $before = $DB->get_record('user', ['id' => $colleague->id]);
        try {
            employee_service::update_employee($uuid, (int)$colleague->id, (int)$hr->id,
                $this->data($colleague, 'attacker@example.com'));
            $this->fail('Email change of another account must be rejected.');
        } catch (\moodle_exception $e) {
            $this->assertSame('nopermissions', $e->errorcode);
            $this->assertSame('email', $e->a);
        }
        $this->assertEquals($before, $DB->get_record('user', ['id' => $colleague->id]));
        $this->assertSame(0, $DB->count_records(access_role_service::AUDIT_TABLE, ['eventkind' => 'employee_email_changed']));
    }

    public function test_other_fields_self_and_site_admin_still_work(): void {
        global $DB;
        [$uuid, $hr, $colleague, $adminid] = $this->fixture();
        $this->setUser($hr);
        employee_service::update_employee($uuid, (int)$colleague->id, (int)$hr->id,
            $this->data($colleague, 'COLLEAGUE@example.com'));
        $this->assertSame('Changed', $DB->get_field('user', 'firstname', ['id' => $colleague->id]));
        $this->assertSame('colleague@example.com', $DB->get_field('user', 'email', ['id' => $colleague->id]));
        employee_service::update_employee($uuid, (int)$hr->id, (int)$hr->id, $this->data($hr, 'hr.new@example.com'));
        $this->assertSame('hr.new@example.com', $DB->get_field('user', 'email', ['id' => $hr->id]));
        $this->setAdminUser();
        employee_service::update_employee($uuid, (int)$colleague->id, $adminid,
            $this->data($colleague, 'colleague.new@example.com'));
        $this->assertSame('colleague.new@example.com', $DB->get_field('user', 'email', ['id' => $colleague->id]));
        $this->assertSame(2, $DB->count_records(access_role_service::AUDIT_TABLE, ['eventkind' => 'employee_email_changed']));
    }
}
