<?php
namespace local_kbacorporate;

defined('MOODLE_INTERNAL') || die();

use local_kbacorporate\local\implementation_entry_service;
use local_kbacorporate\local\repository;

/**
 * Access regression tests for the BMS implementation company selector.
 *
 * An empty selection drives the "company not connected" empty state on
 * implementation.php; it must never widen access to another company.
 *
 * @covers \local_kbacorporate\local\implementation_entry_service
 */
final class implementation_entry_service_test extends \advanced_testcase {
    /**
     * @param string $name
     * @param int $active
     * @return int
     */
    private function create_company(string $name, int $active = 1): int {
        global $DB;
        return (int)$DB->insert_record('local_kbacorp_company', (object)[
            'name' => $name,
            'active' => $active,
            'timecreated' => time(),
            'timemodified' => time(),
        ]);
    }

    public function test_user_without_companies_gets_empty_selection(): void {
        $this->resetAfterTest();
        $user = $this->getDataGenerator()->create_user();
        $this->create_company('Unrelated Company');
        $this->assertSame([], implementation_entry_service::manageable_companies((int)$user->id));
    }

    public function test_company_manager_sees_only_own_company(): void {
        $this->resetAfterTest();
        $manager = $this->getDataGenerator()->create_user();
        $owncompany = $this->create_company('Manager Company');
        $othercompany = $this->create_company('Other Company');
        repository::add_member($owncompany, (int)$manager->id, 'manager');

        $companies = implementation_entry_service::manageable_companies((int)$manager->id);
        $this->assertArrayHasKey($owncompany, $companies);
        $this->assertArrayNotHasKey($othercompany, $companies);
        $this->assertCount(1, $companies);
    }

    public function test_regular_employee_cannot_select_company_implementation(): void {
        $this->resetAfterTest();
        $employee = $this->getDataGenerator()->create_user();
        $companyid = $this->create_company('Employee Company');
        repository::add_member($companyid, (int)$employee->id, 'employee');

        $this->assertSame([], implementation_entry_service::manageable_companies((int)$employee->id));
    }

    public function test_department_manager_cannot_select_company_implementation(): void {
        global $DB;
        $this->resetAfterTest();
        $deptmanager = $this->getDataGenerator()->create_user();
        $companyid = $this->create_company('Department Company');
        $now = time();
        $departmentid = (int)$DB->insert_record('local_kbacorp_department', (object)[
            'companyid' => $companyid,
            'name' => 'Sales',
            'active' => 1,
            'timecreated' => $now,
            'timemodified' => $now,
        ]);
        $DB->insert_record('local_kbacorp_dept_member', (object)[
            'departmentid' => $departmentid,
            'userid' => (int)$deptmanager->id,
            'deptrole' => 'manager',
            'timecreated' => $now,
            'timemodified' => $now,
        ]);

        // The company is visible elsewhere for the department scope...
        $this->assertArrayHasKey($companyid,
            \local_kbacorporate\local\access::get_allowed_companies((int)$deptmanager->id));
        // ...but the company-wide implementation entry stays closed.
        $this->assertSame([], implementation_entry_service::manageable_companies((int)$deptmanager->id));
    }

    public function test_inactive_company_is_not_selectable(): void {
        $this->resetAfterTest();
        $manager = $this->getDataGenerator()->create_user();
        $companyid = $this->create_company('Inactive Company', 0);
        repository::add_member($companyid, (int)$manager->id, 'manager');

        $this->assertSame([], implementation_entry_service::manageable_companies((int)$manager->id));
    }
}
