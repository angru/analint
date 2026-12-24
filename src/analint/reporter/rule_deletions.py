"""Join recorded full-review trial evidence by concrete rule occurrence."""


def _occurrence(row: dict) -> tuple[str, str, int, str]:
    return row["action_id"], row["component"], row["index"], row.get("path", "")


def report_rule_deletions(review: dict) -> None:
    examples = review["example_trials"]
    properties = review["property_trials"]
    property_rows = {_occurrence(row): row for row in properties["rows"]}
    baseline = properties.get("baseline", {})
    no_obligations = (
        baseline.get("verdict") == "PASS"
        and baseline.get("checks_present") is True
        and baseline.get("has_obligations") is False
    )
    if no_obligations:
        absent_status = "no_obligations"
    elif properties["status"] == "completed":
        absent_status = "missing"
    elif properties["status"] == "skipped":
        absent_status = "skipped"
    else:
        absent_status = "pending"

    missed = []
    unresolved = []
    for example in examples["rows"]:
        prop = property_rows.get(_occurrence(example))
        property_status = prop["status"] if prop is not None else absent_status
        if example["status"] == "detected" or property_status == "detected":
            continue
        row = {
            **{key: example[key] for key in ("action_id", "component", "index", "rule", "source")},
            "example_status": example["status"],
            "property_status": property_status,
        }
        if "path" in example:
            row["path"] = example["path"]
        if prop is not None and "reason" in prop:
            row["property_reason"] = prop["reason"]
        if example["status"] in ("missed", "untested") and property_status in (
            "passed",
            "no_obligations",
        ):
            missed.append(row)
        else:
            unresolved.append(row)

    # Unfinished example trials have no recorded occurrence identity. Known
    # survivors awaiting property trials are already counted in unresolved.
    pending_examples = examples["total"] - len(examples["rows"])
    complete = (
        examples["status"] == "completed"
        and (properties["status"] == "completed" or no_obligations)
        and not unresolved
        and not pending_examples
    )
    review["rule_deletions"] = {
        "status": "completed" if complete else "incomplete",
        "example_stage": examples["status"],
        "property_stage": properties["status"],
        **({"property_skip_code": properties["skip_code"]} if "skip_code" in properties else {}),
        "missed": missed,
        "unresolved": unresolved,
        "pending_examples": pending_examples,
    }
