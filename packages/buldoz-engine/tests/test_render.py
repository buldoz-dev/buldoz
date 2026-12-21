"""◆ DX audit E4, E5: the plan and apply output a reviewer reads (render)."""

from buldoz_engine.render import render_outcomes, render_plan

NAMES = {"/QueueName": "queue_name", "/VisibilityTimeout": "visibility_timeout", "/Tags": "tags",
         "/Tags/*/Key": "key", "/Tags/*/Value": "value", "/Arn": "arn", "/QueueUrl": "queue_url",
         "/RedrivePolicy": "redrive_policy", "/RedrivePolicy/maxReceiveCount": "max_receive_count",
         "/RedrivePolicy/deadLetterTargetArn": "dead_letter_target_arn"}
ENTRY = {"names": NAMES, "ownership": {"tag_property": ["Tags"], "tag_format": "list_kv"}}


def _plan(**extra):
    return {
        "stack": "demo", "subtrees": [""],
        "registry": {"aws:AWS::SQS::Queue": {"entry": ENTRY}},
        "nodes": {"dlq": {"type": "aws:AWS::SQS::Queue"}, "queue": {"type": "aws:AWS::SQS::Queue"}},
        "actions": [
            {"id": "a1", "kind": "create", "address": "dlq", "type": "aws:AWS::SQS::Queue", "reason": "new resource",
             "after": {"QueueName": "dlq-x1", "Tags": [{"Key": "buldoz:stack", "Value": "demo"},
                                                         {"Key": "owner", "Value": "me"}]}},
            {"id": "a2", "kind": "create", "address": "queue", "type": "aws:AWS::SQS::Queue",
             "reason": "new resource",
             "after": {"QueueName": "q-x2", "VisibilityTimeout": {"$t": "hmac", "k": "k1", "v": "ab"},
                       "RedrivePolicy": {"maxReceiveCount": 5, "deadLetterTargetArn": {
                           "$t": "unknown", "from": {"address": "dlq", "path": ["Arn"]}}},
                       "Tags": [{"Key": "buldoz:stack", "Value": "demo"}]}},
            {"id": "a3", "kind": "update", "address": "old", "type": "aws:AWS::SQS::Queue", "reason": "config change",
             "diff": [{"path": ["VisibilityTimeout"], "before": 30, "after": 60},
                      {"path": ["Tags", "owner"], "before": "a", "after": "b"},
                      {"path": ["RedrivePolicy", "maxReceiveCount"], "before": 3, "after": 5}]},
        ],
        "unknowns": [{"value": {"address": "dlq", "path": ["Arn"]},
                      "flows_into": [{"action": "a2", "path": ["RedrivePolicy"], "effect": "update",
                                      "certain": True}]}],
        "exports": [{"name": "queue_name", "change": "added", "after": {"$t": "ref", "address": "queue",
                                                                         "path": ["QueueName"]},
                     "sensitive": False, "readers": []},
                    {"name": "dlq_url", "change": "added", "after": {"$t": "ref", "address": "dlq",
                                                                      "path": ["QueueUrl"]},
                     "sensitive": False, "readers": []},
                    {"name": "token", "change": "added", "after": {"$t": "secret", "ref": "env:T"},
                     "sensitive": True, "readers": []},
                    {"name": "stage", "change": "added", "after": "dev", "sensitive": False, "readers": []}],
        "summary": {"counts": {"create": 2, "update": 1}},
        **extra,
    }


def test_plan_lists_create_inputs_unknowns_and_export_values_in_the_program_spelling():
    text = render_plan(_plan(), export_values={"queue_name": "q-x2"})
    lines = text.splitlines()
    # a create's inputs, without the ownership markers; a property left with only markers is not listed
    dlq = lines[lines.index("  + create          dlq  (aws:AWS::SQS::Queue)") + 1:][:3]
    assert dlq == ["      reason: new resource", '      queue_name: "dlq-x1"', '      tags.owner: "me"']
    queue = lines[lines.index("  + create          queue  (aws:AWS::SQS::Queue)") + 1:][:5]
    assert queue == ["      reason: new resource", '      queue_name: "q-x2"',
                     "      redrive_policy.dead_letter_target_arn: (known after apply: dlq.arn)",
                     "      redrive_policy.max_receive_count: 5",
                     "      visibility_timeout: (sensitive)"]
    # diff paths in the program spelling; map keys (tags) as written
    assert "      visibility_timeout: 30 → 60" in lines
    assert '      tags.owner: "a" → "b"' in lines
    assert "      redrive_policy.max_receive_count: 3 → 5" in lines
    # which values are known only after apply, and where they go
    assert "  1 value(s) known only after apply:" in lines
    assert "    dlq.arn → queue.redrive_policy" in lines
    # export values: known now, a ref known only after apply, sensitive, a literal (plan file)
    assert "  export queue_name: added = q-x2" in lines
    assert "  export dlq_url: added = (known after apply: dlq.queue_url)" in lines
    assert "  export token: added = (sensitive)" in lines
    assert "  export stage: added = dev" in lines

    registry = render_plan(_plan(), program_names=False)
    assert "      VisibilityTimeout: 30 → 60" in registry and "    dlq.Arn → queue.RedrivePolicy" in registry


def test_deno_plan_spells_properties_in_camel_case():
    """13 § Program spelling (F2): a `[project] runtime = "deno"` program
    reads its paths back in camelCase (12 § C2); map keys stay as written."""
    text = render_plan(_plan(), runtime="deno", export_values={"queue_name": "q-x2"})
    lines = text.splitlines()
    queue = lines[lines.index("  + create          queue  (aws:AWS::SQS::Queue)") + 1:][:5]
    assert queue == ["      reason: new resource", '      queueName: "q-x2"',
                     "      redrivePolicy.deadLetterTargetArn: (known after apply: dlq.arn)",
                     "      redrivePolicy.maxReceiveCount: 5",
                     "      visibilityTimeout: (sensitive)"]
    assert "      visibilityTimeout: 30 → 60" in lines
    assert '      tags.owner: "a" → "b"' in lines  # a map key is not a registry name: kept
    assert "    dlq.arn → queue.redrivePolicy" in lines
    assert "  export dlq_url: added = (known after apply: dlq.queueUrl)" in lines


def test_create_inputs_fold_past_the_limit_unless_verbose():
    from buldoz_engine.render import CREATE_LINES

    plan = _plan()
    plan["actions"][0]["after"].update({f"Prop{i:02d}": i for i in range(CREATE_LINES + 3)})
    folded = render_plan(plan)
    assert "      … 5 more (-v shows all)" in folded and "Prop14" not in folded
    full = render_plan(plan, verbose=1)
    assert "more (-v shows all)" not in full and "      Prop14: 14" in full


def test_apply_report_lists_what_was_not_streamed_then_the_values():
    outcomes = {"a1": {"id": "a1", "address": "dlq", "kind": "create", "status": "done", "seconds": 5.12},
                "a2": {"id": "a2", "address": "queue", "kind": "create", "status": "blocked",
                       "error": {"message": "a dependency is failed"}},
                "a3": {"id": "a3", "address": "fast", "kind": "update", "status": "done", "seconds": 0.012}}
    text = render_outcomes(outcomes, "failed", [{"name": "queue_name", "change": "added"}],
                           shown={"a1"}.__contains__, values={"queue_name": "q-x2", "cfg": {"a": 1}})
    assert text.splitlines() == [
        "  done      update fast (12 ms)",
        "  blocked   create queue: a dependency is failed",
        "Exports written: queue_name (added).",
        "Outputs:",
        "  queue_name = q-x2",
        '  cfg = {"a": 1}',
        "Apply failed.",
    ]
    assert "  done      create dlq (5.1 s)" in render_outcomes(outcomes, "failed")


def test_adopt_shows_what_its_update_changes():
    """#40: an adopt's diff prints as an update's (before: the object found);
    an empty one says the object already matches."""
    adopt = {"id": "a1", "kind": "adopt", "address": "legacy", "type": "aws:AWS::SQS::Queue",
             "reason": "adopt existing object", "after": {"QueueName": "legacy", "VisibilityTimeout": 60},
             "diff": [{"path": ["VisibilityTimeout"], "class": "config", "before": 30, "after": 60},
                      {"path": ["RedrivePolicy"], "class": "config", "after": {"maxReceiveCount": 5}}]}
    lines = render_plan(_plan(actions=[adopt], summary={"counts": {"adopt": 1}})).splitlines()
    at = lines.index("  < adopt           legacy  (aws:AWS::SQS::Queue)")
    assert lines[at + 1:at + 4] == ["      reason: adopt existing object", "      visibility_timeout: 30 → 60",
                                    '      redrive_policy: (absent) → {"maxReceiveCount": 5}']
    lines = render_plan(_plan(actions=[{**adopt, "diff": []}], summary={"counts": {"adopt": 1}})).splitlines()
    assert lines[at + 2] == "      the object matches the program (its update writes the ownership markers only)"
