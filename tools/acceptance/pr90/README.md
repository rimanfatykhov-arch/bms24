# Task Center UI release acceptance

This is a selectively assembled candidate, not a deployment. Input SHAs and independent reviews are in origins.json. The only product change against main is task_center.css (PR90 menus + PR99 discussion overlap fix). No schema, ACL, Moodle Core or business-rule changes; no PR92/SaaS architecture. Existing FULL/security/Corporate/shadow/merge gates remain intact.

The dedicated pull-request workflow runs only for release/* branches. It builds one deterministic install ZIP in a separate job, with source checkout SHA/tree, PR head/base, component versions, input origins, per-file hashes and SHA256SUMS. Both DB jobs download that same immutable artifact, compare it to their exact checkout and verify installed bytes after upgrade/cache purge. They never rebuild the package. Source archive is not an install artifact.

Disposable GitHub-hosted Ubuntu22, Moodle4.1.22 at b27f0816159a7555a0b3ad9ff2f8f8ef701a29fa, PHP8.1, pinned MariaDB10.11.19/Percona8.0.46-37 and Playwright1.49.1. Synthetic A/B only; no live data, shared volumes, real email or integrations. Browser requests are loopback-scoped; this is not an OS-level outbound firewall claim. Never run these scripts on production/staging or a shared runner.

Sequence: prove known baseline overlap using real DOM/normal click, retain expected before failure explicitly → snapshot full code+DB+moodledata → install exact ZIP → M01–M10, menus/keyboard/mobile, writes/CSRF/downloads, owned/legacy repeated pointer/keyboard messages, new-file foreign/revoked ACL → full restore → before restart require equal DB dump, every code and moodledata file hash → after restart history/ACL/files checks using baseline file identities → reinstall same ZIP and repeat. Reports include timings and comparison policy; cache/session temp files may change after restart. Synthetic timings do not establish production RPO/RTO.

Actual baseline failure is not treated as candidate PASS. Candidate and reinstall must succeed without CSS overrides, force-click, JS submit, removed panels or weakened ACL. Layout experiments are diagnostic only; real repeated sends use normal interaction and verify exactly one persisted message after reload. The server's existing post→Discussion redirect is preserved; each repeat explicitly returns to Overview to test the compact composer.

Public artifacts contain package/manifest/reports/screenshots only. Never upload config.php, actors.private.json, SQL, snapshots or private server logs. One report applies only to its recorded source/tree/package. Keep the release head frozen after acceptance; changes require rebuilt evidence. Production requires separate read-only baseline verification, tested real backup/restore, owner approval for the exact candidate/target/window and release smoke/rollback plan. No GitHub Release publication, merge or deploy is authorized by CI.

## R5c (2026112401) upgrade path

For an R5c candidate the rehearsal reproduces the #197 baseline (2026112301) with submitted reports, installs the
accepted R5a plugin `6cd6c35` (2026112400, main 74e00c4) and repeats its upgrade, then upgrades to the candidate
(2026112400 → 2026112401) and repeats that upgrade. `report.upgrade_transition` and `report.accepted_r5a_baseline`
record the verified baseline. Before the restore, `daily_reports_reminder_cron.php` creates a synthetic company and
checks that the reminder reaches each member once and that repeated runs (service and the registered scheduled task)
add no notification or message. Synthetic disposable data only.

Reminder regression (owner finding #176, 30.11.2026: a 00:15 Moscow deadline had a 00:00-00:15 window and no run of
the hourly task at :20). `daily_reports_reminder_cron.php` runs in separate phases (`setup`, `count`, `service`,
`finish`); each writes its evidence to its own new JSON file and prints nothing. Company A has a 00:15 deadline, D the
usual 12:00, C a switched-off calendar, plus a non-member user and the site administrator. On clean data, before any
direct service call, the registered task runs through the standard `admin/cli/scheduled_task.php` under libfaketime:
at the deadline and 5 minutes after it (nothing), at the registered run inside the window that `setup` computes from
the unchanged schedule (one BMS row and one Moodle message per member of A) and again (nothing). Then the service is
called for D's 12:00 deadline and repeated. `daily_reports_upgrade_policy.reminder_regression()` accepts only exit
code 0, empty fixture output, strict JSON evidence, completed task runs with exactly one counter line
(`mtrace()` writes straight to STDOUT, which `ob_start()` does not capture; run 46245994829 failed on that) and the
exact counts. Every command with exit code, stdout and stderr is kept in `public/reminder-cron-output.txt`.
