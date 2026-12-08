# Implementation entry: "company not connected" empty state

Supersedes closed PR #19 (Stage 1882), rebuilt on main `85ed6c21`.

## Change

`local/kbacorporate/implementation.php` without `companyid`: when the user has the
implementation capability but no active company with full company access, the page
used to throw `companynotallowed`. It now renders an informational empty state with a
link to `/local/kbacompany/index.php?list=1`.

- Company selection moved unchanged into
  `local_kbacorporate\local\implementation_entry_service::manageable_companies()`
  (`access::get_allowed_companies()` filtered by `access::has_full_company_access()`).
- No ACL change: same capability checks, same company filter; department-only managers,
  employees, revoked and inactive companies still get no company. Nothing is created or granted.
- No schema, no version bump, no capability, no privacy change. Two new RU/EN strings
  (`implementationnocompany`, `implementationopencompanylist`).
- Explicit `companyid` requests are untouched (still `companynotallowed` when not allowed).

## Inventory (SHA-256, CRLF→LF)

| Path | Before | After |
|---|---|---|
| local/kbacorporate/implementation.php | 35e39cf7f3c9c5b793ed84207f75cde76137edee0a38eba04b18c84281d6e4f0 | 7730c4856aabcd8936936afaacacef68f54206493266fbbf1e66ecf5843b0530 |
| local/kbacorporate/lang/en/local_kbacorporate.php | 6416371f311ff12fb576c7053495f9370b89c3d784a82293401de141cc465302 | d002f6969313ef1457c0dd88e620c4cc4a8939f0c3f599762b670322484723ea |
| local/kbacorporate/lang/ru/local_kbacorporate.php | d15bb5728fa6550ecd9396accdf8bdda6490aa9c6e49948cd9f072dfde0acb87 | 8e242cf829f184f3ab5c06c2e1253d5b7e596840e4e4e61266232d7ad777851f |
| local/kbacorporate/classes/local/implementation_entry_service.php | (new) | 41a33f4bcc3a0bf01814c7ca2712666c4b604fa44db6a98b12c034f1fabe933c |
| local/kbacorporate/tests/implementation_entry_service_test.php | (new) | 63e54887021ec854b0e808103813003024b9406aa514501508571272c4826a06 |
| docs/reconcile/corporate-api126-source.json | 95f5c6fd853b1167a6be761617bca56423ee93d65d6ac31600b534c0a3240415 | ec757bf6581e391ed846985da8a900a8da8512609d6b1320983dfb273556c206 |
| tools/check_corporate_api126.py | 8cd273417f3a75dd1955b8ec5f30285ef527d45767afdd92c3fc3d151e26bf92 | 890de10ce9089fb0231cae40f502bdca81dd0457e224d832938fadec03bdabae |

`check_corporate_api126.py`: inventory count 817 → 819 (two added files). The new
manifest and gate hashes are pinned in `tools/check_pr53_pr56_integration.py`.

## Installable package (Corporate2613-derived)

Production Corporate is the Corporate2613-derived 2026111100 package, built by
`tools/build_corporate2613.py` from base `687c230` plus `release/corporate2613/compatibility.patch`,
never from this `local/kbacorporate` tree. The same five changes are carried into that patch
(exact apply, no offsets); `manifest.json` gains `added_paths` for the two new files
(`file_count` 830 -> 832) and the builder accepts only exactly those. The resulting tree differs
from the previous package in these five paths only.

## Release note

Version is not bumped (2026111100), so rollback is code-only. Deploy and rollback must purge
caches (`admin/cli/purge_caches.php`): new autoloaded class `implementation_entry_service`
(review finding R1) and new language strings. Release is a separate decision; not deployed.
