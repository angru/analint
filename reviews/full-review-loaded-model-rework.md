# Loaded-model review test reconciliation

Baseline for test reconciliation: `54cc90e`. Implementation starts from the accepted experiment at `1a7e4e90`.

The static impact suite retains its 28 tests of declaration changes, affected consumers, lost references, comparisons, loops, import resolution and the CLI/MCP contract. The loaded-model tests retain current validation, concrete deletion replay, source identity and fresh-process history checks. The rework restores baseline eligibility, parameter/Enabled identity, nested and conditional replay, repeated flow steps, load-time deadline, indirect imports and initializer coverage. New example tests exercise the requested downstream failures, missing checkout effect, display identity and read inputs.

The following lists enumerate old test functions whose exact names are deliberately absent. Parameterized cases are grouped under their test function. Some assertions in these tests concerned products of a removed report format. The corresponding loaded declarations and executable checks are covered by the current comparison and replay suite.

## Removed static impact inventories

These tests depended on fields removed by the accepted experiment. The static reference graph remains covered by the retained impact tests. Typed loaded changes, check fixtures, membership and action components are now asserted by `test_loaded_rule_check_and_domain_rows`, `test_enabled_target_and_initial_and_limits`, scope/enum tests, the dynamic-membership tests and the example review cases.

### `changed_field_rules` (2)

- `test_field_rule_source_evidence`
- `test_field_inventory_ignores_equivalent_written_rules`

### `check_dependency_review` (17)

- `test_direct_check_dependency_review_shared_values`
- `test_direct_check_dependency_imports_and_rebinding`
- `test_dependency_review_follows_cross_module_values`
- `test_dependency_review_resolves_deep_rebinding_in_each_module`
- `test_dependency_review_shortest_chains_and_cycles`
- `test_named_whole_argument_uses_inline_loss_rules`
- `test_named_list_with_tracked_in_place_edit_requires_review`
- `test_dependency_review_reports_indirect_predicate_consumers`
- `test_direct_check_dependency_review_ignores_out_of_scope_edits`
- `test_imported_query_constructor_switch`
- `test_unrelated_constructor_imports_are_ignored`
- `test_aliased_membership_and_harmless_constructor_renames`
- `test_bare_submodule_constructor_imports_preserve_check_and_membership_inventory`
- `test_unresolved_check_helper_body`
- `test_unresolved_generated_registrations`
- `test_aliased_checks_follow_static_and_opaque_dependencies`
- `test_unresolved_imported_inputs_cycles_and_generated_assertions`

### `changed_checks` (35)

- `test_changed_checks_with_rule_edit_and_no_source_execution`
- `test_changed_check_inputs_predicates_and_reverse_direction`
- `test_changed_check_order_and_duplicate_occurrences`
- `test_changed_repeated_payloads_and_actions`
- `test_deleted_and_opaque_checks`
- `test_changed_then_list_reference_is_opaque`
- `test_changed_checks_ignore_benign_edits`
- `test_changed_property_checks_and_no_source_execution`
- `test_removed_property_check`
- `test_aliased_property_edit_and_deletion`
- `test_aliased_scenario_flow_action_spec_and_coverage`
- `test_constructor_becomes_unrecognizable_through_import`
- `test_query_constructor_switch`
- `test_query_reversal_with_unchanged_multiple_roots`
- `test_changed_query_defaults_and_search_inputs`
- `test_opaque_property_replacements`
- `test_changed_properties_ignore_benign_edits`
- `test_changed_action_and_spec_checks_without_source_execution`
- `test_order_exploration_limit_is_reported_without_action_edits`
- `test_action_and_spec_predicate_occurrences`
- `test_new_exploration_limits_from_empty_or_default`
- `test_new_actions_with_explicit_exploration_limits`
- `test_scalar_old_change_rules`
- `test_spec_initial_and_budget_defaults`
- `test_removed_and_replaced_action_and_spec_declarations`
- `test_opaque_action_and_spec_check_edits`
- `test_action_and_spec_checks_ignore_benign_edits`
- `test_membership_drops_unchanged_checks_without_executing_either_revision`
- `test_membership_losses_from_contract_removal_or_edit`
- `test_opaque_membership_uses_resolved_named_constructor`
- `test_membership_deleted_declaration_has_independent_change_row`
- `test_action_rules_record_last_guard_and_effect_without_execution`
- `test_action_rule_declaration_changes`
- `test_action_rule_opaque_inputs_and_independent_components`
- `test_action_rule_benign_edits`

### `membership_review` (10)

- `test_membership_retained_by_other_registration_and_benign_moves`
- `test_membership_resolves_rebound_imports_by_key_not_id`
- `test_membership_changed_opaque_list_keeps_uncertainty_local`
- `test_membership_opaque_imports_prevent_definite_losses`
- `test_membership_unchanged_opaque_registration_and_pure_additions`
- `test_membership_chained_assignments_share_declaration_identity`
- `test_membership_opaque_contract_list_and_direct_list_source_edit`
- `test_action_membership_resolves_named_actions_in_both_directions`
- `test_action_membership_from_contract_import`
- `test_action_membership_addition_with_unchanged_opaque_list`

### `action_membership_review` (3)

- `test_action_membership_ignores_moves_duplicates_and_unused_contracts`
- `test_action_membership_opposite_opaque_registration`
- `test_action_membership_changed_opaque_list_with_unchanged_registration`

### `unresolved_check_review` (7)

- `test_unresolved_generated_assertion_list_inputs`
- `test_unresolved_helper_input_rebinding`
- `test_unresolved_starred_list_tracked_edit`
- `test_unresolved_explicit_action_checks_are_independent`
- `test_unresolved_unpacking_and_explicit_components`
- `test_unresolved_registration_options_review_once`
- `test_unresolved_review_ignores_static_additions_and_unrelated_edits`

### `changed_action_rules` (4)

- `test_action_rule_occurrences_and_replacements`
- `test_action_rule_order_tracks_relative_guard_order_only`
- `test_action_rule_emissions_parameters_and_binding_filters`
- `test_action_rule_constructor_aliases_resolve_per_revision`

## Superseded full-review cases

### Removed source rewrite and additive proof policies

These tests exercised the old authorization of specific extractions, equivalent guards and scenario/action additions. Such source changes now stay open when the loaded model agrees. `test_supported_identity`, `test_equal_loaded_model_changed_expression_has_locations`, the current-input observations and the shipped example cases exercise the new rule.
- `test_pure_scenario_additions`
- `test_scenario_addition_near_misses`
- `test_action_and_scenario_additions`
- `test_covered_identical_guard_rewrite`
- `test_identical_guard_rewrite_uses_exact_firing_and_preserves_strict`
- `test_equivalent_guard_rewrite_review_stays_open`
- `test_exact_name_extraction`
- `test_exact_name_extraction_keyword_operand`
- `test_name_extraction_indirect_namespace_read`
- `test_literal_description_edit`
- `test_name_extraction_near_misses`
- `test_source_safety_distinctions`
- `test_identity_rewrite_preserves_baseline_precedence`
- `test_interrupted_identical_guard_review_keeps_reasons`

### Removed historical restoration trials (37)

The accepted experiment compares loaded before/after values and no longer builds or executes historical per-occurrence variants. The loaded change rows and current deletion trials are exercised independently.

- `test_restore_previous_age_threshold`
- `test_restore_shared_guard_in_each_importing_action`
- `test_restore_each_retained_occurrence_with_a_direct_edit`
- `test_unavailable_retained_named_guard`
- `test_retained_named_guard_with_changed_import_binding`
- `test_retained_named_guard_ignores_formatting_and_unrelated_edits`
- `test_final_guard_removal_without_relevant_examples`
- `test_guard_deletions_insert_relative_to_retained_neighbours`
- `test_guard_replacements_are_independent`
- `test_restore_threshold_inside_compound_guard`
- `test_independent_nested_restorations`
- `test_restore_removed_conjunct_at_current_position`
- `test_restore_named_compound_at_each_action_use`
- `test_compound_restoration_limits`
- `test_compound_restoration_shape`
- `test_unavailable_guard_restoration_alignment`
- `test_compound_restoration_keeps_unsupported_nested_definition_visible`
- `test_restore_enum_and_named_boolean_guards`
- `test_restoration_never_executes_base_code`
- `test_restoration_resolves_local_imports_and_rejects_changed_named_binding`
- `test_guard_restoration_respects_stage_baselines`
- `test_covered_effect_edit_without_added_scenarios`
- `test_restore_previous_effect_value`
- `test_restore_shared_integer_effects_independently`
- `test_unavailable_named_effect`
- `test_unavailable_named_effect_with_changed_import_binding`
- `test_named_effect_ignores_formatting_and_new_uses`
- `test_restore_final_effect`
- `test_effect_replacements_match_targets_independently`
- `test_restore_boolean_and_enum_effects`
- `test_unavailable_effect_restorations`
- `test_unavailable_effect_bindings`
- `test_unavailable_effect_restoration_with_opaque_base_arguments`
- `test_unavailable_effect_evidence_uses_field_correspondence`
- `test_unavailable_effect_restoration_names_unverified_current_effect`
- `test_effect_addition_has_no_restoration`
- `test_interrupted_restorations_keep_completed_evidence`

### Removed review-only solver comparisons (9)

Full review no longer compares accepted transitions using the optional solver. The standalone mutation command retains its own solver and its existing tests.

- `test_compare_deletions_on_legal_inputs`
- `test_comparison_checks_assumptions_and_ignores_limits`
- `test_joint_deletion_preserves_original_indices_and_shared_guards`
- `test_comparison_only_loads_solver_for_full_review_misses`
- `test_deletion_comparison_preserves_partial_evidence`
- `test_compare_restored_threshold`
- `test_compare_restored_final_effect_with_terminal_lock`
- `test_compare_repeated_and_shared_restoration_rows`
- `test_comparison_outcomes`

### Removed report inventories (3)

These assertions require the removed `action_execution`, source occurrence inventory, or duplicated static declaration rows. Firing notes, concrete trial IDs, and terminal/JSON change rows retain dedicated tests.

- `test_full_review_prints_duplicate_action_declaration_once`
- `test_full_execution_ignores_failed_examples_and_incomplete_graphs`
- `test_group_source_for_current_deletion_trials`

### Replaced by fresh-process and loaded-report tests (24)

The old tests either mocked the in-process review implementation, asserted a superseded reporting layout, or duplicated coverage in the current suite. The live deadline tests (`test_timeout_preserves_current_result`, `test_default_shared_deadline_and_longer_override`, `test_current_loading_deadline_is_inconclusive`, `test_partial_deletions_keep_completed_rows`) retain interruption coverage. The loaded row tests, origin tests, conditional and cyclic package tests, current baseline tests, and current deletion replay tests retain the behavior. Ordinary/base work is gated by `test_ordinary_and_base_do_not_import_review`. The new `test_property_trials_keep_equal_rules_by_binding_and_index` and `test_loaded_bytecode_without_python_source_keeps_review_open` replace the corresponding names below.

- `test_default_deadline_before_review_prepared`
- `test_default_alarm_during_loading`
- `test_default_deadline_keeps_structural_failure_during_source_comparison`
- `test_missing_loaded_source_is_a_comparison_error`
- `test_loaded_bytecode_without_python_source_is_a_comparison_error`
- `test_loaded_source_through_external_alias_is_a_comparison_error`
- `test_unchanged_initializers_and_unrelated_packages_keep_review_closed`
- `test_source_fallback_without_detailed_inventory`
- `test_action_registration_review_uses_declaration_identity`
- `test_field_edit_has_independent_review_evidence`
- `test_identical_source_or_formatting_only_is_pass`
- `test_base_is_not_executed_and_source_statements_are_reported`
- `test_current_failures_take_precedence`
- `test_full_usage_errors`
- `test_comparison_error_and_current_load_error`
- `test_library_rejects_partial_selection`
- `test_interrupted_check_retains_prepared_review`
- `test_deadline_during_example_trials_retains_completed_rows_and_lock`
- `test_interrupted_examples_without_property_obligations`
- `test_rule_deletions_keep_equal_rules_by_binding_and_index`
- `test_deadline_during_later_property_trial_preserves_baseline`
- `test_interrupted_conditional_example_trial_retains_branch_path`
- `test_ordinary_and_base_checks_skip_full_review_work`
- `test_removed_last_guard_keeps_review_open`

### Changed dependency policy (1)

- `test_full_review_ignores_loaded_environment_modules` previously used names such as `.venv/lib` and `site-packages` to ignore untracked project modules. The new rule covers every project module that executes, regardless of its directory spelling. Genuine installed runtime modules remain trusted inputs. Untracked project inputs must not silently qualify for PASS.
