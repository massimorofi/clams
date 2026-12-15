# Child-issue coverage map

One row per child issue of the goal epic. Each row names the test node id
that exercises the issue, or an explicit `not-planned: <reason>` note when
the issue was deliberately not implemented. The pin
`tests/unit/test_child_issue_coverage.py` enforces that every child issue
appears exactly once in this file, that every referenced node id is actually
collected by pytest, and that the file owning a node id cites the issue it
covers.

| Issue | Track | Test node id |
|---|---|---|
| #407 | intake/telegram | `tests/unit/test_project_revalidation.py::test_revalidate_registered_projects_flags_drift` |
| #408 | intake/telegram | `tests/unit/test_board_sweep_resilience.py::test_board_sweep_fetch_error_isolation_does_not_abort_sweep` |
| #491 | intake/telegram | `tests/unit/test_intake_terminal_ready_card.py::test_terminal_ready_signal_closed_issue_moved_to_done` |
| #492 | intake/telegram | `tests/unit/test_claudio_telegram_docs_consistency.py::test_ci_wires_the_telegram_script` |
| #493 | intake/telegram | `tests/unit/test_claudio_telegram_docs_consistency.py::test_claudio_telegram_docs_match_the_wired_behavior` |
| #494 | gate/test-contract | `tests/unit/test_gate_test_contract.py::test_gate_test_contract_focused_location_is_tests_unit` |
| #495 | gate/test-contract | `tests/unit/test_exit_137.py::test_exit_137_kill_reasons_are_distinct` |
| #496 | landing | `tests/unit/test_landing_track.py::test_branch_ancestry_detects_stale_and_already_landed` |
| #499 | retry | `tests/unit/test_gate_retry_track.py::test_retry_summary_only_classified_separately_from_code` |
| #500 | landing | `tests/unit/test_landing_track.py::test_remote_tracking_ref_fetch_leaves_checked_out_branch_alone` |
| #501 | gate/test-contract | `tests/unit/test_clean_tree.py::test_clean_tree_gate_ignores_regenerated_bytecode` |
| #502 | retry | `tests/unit/test_gate_retry_track.py::test_retry_dedupe_drops_duplicate_retry_for_same_issue` |
| #503 | retry | `tests/unit/test_gate_retry_track.py::test_retry_passes_committed_fix` |
| #504 | landing | `tests/unit/test_landing_track.py::test_hotspot_merge_strategy_package_json_deterministic` |
| #505 | landing | `tests/unit/test_landing_track.py::test_conflict_tests_runnable_requirement_in_brief` |
| #506 | gate/test-contract | `tests/unit/test_underscore_filename.py::test_underscore_filename_no_hyphenated_test_files` |
| #507 | landing | `tests/unit/test_landing_track.py::test_landed_on_main_criterion_gates_completion` |
| #508 | landing | `tests/unit/test_landing_track.py::test_scalar_tiebreak_policy_in_conflict_brief` |
| #509 | landing | `tests/unit/test_landing_track.py::test_lockfile_check_gate_added_when_conflict_touches_package_json` |
| #510 | landing | `tests/unit/test_landing_track.py::test_inherit_source_gates_into_resolution_run` |
| #511 | landing | `tests/unit/test_landing_track.py::test_conflict_postmortem_records_files_and_summary` |
| #512 | landing | `tests/unit/test_landing_track.py::test_file_contention_warning_for_overlapping_workflows` |
| #516 | gate/test-contract | `tests/integration/test_env_failure_not_task.py::test_env_failure_not_task_provider_budget_limit` |
| #517 | gate/test-contract | `tests/integration/test_env_failure_not_task.py::test_env_failure_not_task_postmortem_shares_the_taxonomy` |
| #518 | gate/test-contract | `tests/unit/test_gate_env_setup.py::test_gate_env_setup_pnpm_detection_and_install_agree` |
| #519 | gate/test-contract | `tests/unit/test_taxonomy.py::test_taxonomy_gate_classes_are_exclusive` |
| #522 | gate/test-contract | `tests/unit/test_untracked_or_ignored.py::test_untracked_or_ignored_gate_fails_naming_the_file` |
| #523 | gate/test-contract | `tests/unit/test_baseline_preexisting.py::test_baseline_preexisting_partition` |
| #524 | retry | `tests/unit/test_gate_retry_track.py::test_postmortem_full_output_survives_over_budget` |
| #525 | retry | `tests/unit/test_gate_retry_track.py::test_prompt_render_location_pinned_in_plan_default` |
| #527 | retry | `tests/unit/test_gate_retry_track.py::test_predispatch_gate_evidence_reuse_shared_with_gate` |
| #528 | gate/test-contract | `tests/unit/test_pre_dispatch_already_done.py::test_pre_dispatch_gate_commands_already_passing_is_already_done` |
| #529 | gate/test-contract | `tests/unit/test_semantics_check.py::test_semantics_check_behavior_paths_trigger_general_suites` |
| #530 | gate/test-contract | `tests/unit/test_frontend_runner.py::test_frontend_runner_gate_appends_suite_for_frontend_diff` |
| #531 | gate/test-contract | `tests/unit/test_budget_crossing_warning.py::test_warning_fires_when_output_crosses_warn_threshold` |
