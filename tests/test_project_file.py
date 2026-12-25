"""``project_file``: a Project's definition read, checked and digested (T7)."""

from __future__ import annotations

import unittest

from orchestra import project_file

DEFINITION = """\
---
id: orders
title: Orders by channel
max_parallel: 2
tasks:
  - id: schema
    title: Add the channel column
    issue: 463
  - id: report
    title: Report by channel
    depends_on: [schema]
    issue: "#464"
    budget_usd: 5
---

# Orders by channel

## Goal

See the orders of each channel.

## Scope

The orders table and its report.

## Out of scope

The billing.

## Task: schema

Add the column.

Done when: the migration runs both ways.

## Task: report

```
## Goal
```

### Done when

- the report has a line per channel
"""


def parse(text: str = DEFINITION) -> project_file.Definition:
    return project_file.parse(text)


def changed(old: str, new: str, text: str = DEFINITION) -> str:
    """``text`` with ``old``, which it must hold, replaced once."""
    if old not in text:
        raise AssertionError("%r is not in the definition" % old)
    return text.replace(old, new, 1)


def without_report() -> str:
    """The definition without its task ``report``."""
    head = DEFINITION[: DEFINITION.index("## Task: report")]
    start, end = head.index("  - id: report"), head.index("---\n\n# Orders")
    return head[:start] + head[end:]


class TestParse(unittest.TestCase):
    def test_every_field_is_read(self):
        found = parse()
        self.assertEqual(project_file.validate(found), [])
        self.assertEqual((found.id, found.title, found.max_parallel), ("orders", "Orders by channel", 2))
        self.assertIn("each channel", found.goal)
        self.assertIn("orders table", found.scope)
        self.assertIn("billing", found.out_of_scope)
        schema, report = found.tasks
        self.assertEqual((schema.id, schema.depends_on, schema.issue), ("schema", (), "463"))
        self.assertIsNone(schema.budget_usd)
        self.assertEqual((report.depends_on, report.issue, report.budget_usd), (("schema",), "464", 5.0))
        self.assertIn("## Goal", report.section, "a heading in a fenced block is text")
        self.assertIsNone(found.task("nothing"))

    def test_max_parallel_is_one_by_default(self):
        self.assertEqual(parse(changed("max_parallel: 2\n", "")).max_parallel, 1)

    def test_line_ends_and_a_byte_order_mark_change_nothing(self):
        self.assertEqual(parse("\ufeff" + DEFINITION.replace("\n", "\r\n")), parse())

    def refused(self, text: str, *said: str) -> None:
        with self.assertRaises(project_file.ProjectFileError) as caught:
            parse(text)
        for words in said:
            self.assertIn(words, str(caught.exception))

    def test_an_id_that_cannot_be_used_is_refused(self):
        for old, new, said in (
            ("id: orders", "id: my.orders", "holds a dot"),
            ("- id: schema", "- id: a.b", "holds a dot"),
            ("id: orders", "id: Orders", "lower-case"),
            ("- id: schema", "- id: %s" % ("a" * 25), "longer than 24"),
            ("id: orders", "id: 12", "must be text"),
        ):
            with self.subTest(new=new):
                self.refused(changed(old, new), said)
        self.assertEqual(parse(changed("id: orders", "id: %s" % ("a" * 24))).id, "a" * 24)
        self.assertTrue(project_file.id_problem("orders\n", "project"))

    def test_a_windows_device_name_is_no_project(self):
        """On every platform: the folder is shared between Windows and WSL."""
        for name in ("con", "prn", "aux", "nul", "com1", "com9", "lpt1", "lpt9"):
            with self.subTest(name=name):
                self.refused(changed("id: orders", "id: %s" % name), "device name")
                self.assertEqual(project_file.id_problem(name, "task"), "", "a task's id names no folder")
        for name in ("console", "com", "com10", "nul-1"):
            with self.subTest(name=name):
                self.assertEqual(project_file.id_problem(name, "project"), "")

    def test_a_tasks_name_and_back(self):
        self.assertEqual(project_file.task_name("orders", "schema"), "orders.schema")
        self.assertEqual(project_file.split_task_name("orders.schema"), ("orders", "schema"))
        for name in ("schema", "orders.a.b", ".schema", "orders.", "con.schema"):
            with self.subTest(name=name), self.assertRaises(project_file.ProjectFileError):
                project_file.split_task_name(name)

    def test_the_workflows_of_a_task(self):
        self.assertEqual(project_file.workflow_name("orders", "schema", 12), "orders.schema-12")
        for name, workflow, expected in (
            ("orders.schema", "orders.schema-1", True),
            ("orders.schema", "orders.schema-12", True),
            ("orders.schema", "orders.schema-0", False),
            ("orders.schema", "orders.schema-x", False),
            ("orders.schema", "orders.schema-new-1", False),
            ("orders.schema", "orders.schema", False),
            ("463", "463-1", False),
            ("", "-1", False),
        ):
            with self.subTest(name=name, workflow=workflow):
                self.assertEqual(project_file.is_workflow_of(name, workflow), expected)

    def test_what_is_not_known_is_refused(self):
        """A mistyped key or section would otherwise be ignored without a word."""
        self.refused(changed("depends_on:", "depend_on:"), "unknown key 'depend_on'", "depends_on")
        self.refused(changed("max_parallel:", "parallel:"), "unknown key 'parallel'")
        self.refused(changed("## Scope", "## Scoop"), "unknown section `## Scoop`")
        self.refused(changed("## Task: schema", "## Task: shema"), "`## Task: shema` is of no task")

    def test_values_of_the_wrong_kind_are_refused(self):
        for old, new, said in (
            ("max_parallel: 2", "max_parallel: 0", "at least 1"),
            ("max_parallel: 2", "max_parallel: true", "at least 1"),
            ("budget_usd: 5", "budget_usd: -1", "above 0"),
            ("budget_usd: 5", "budget_usd: lots", "above 0"),
            ("depends_on: [schema]", "depends_on: schema", "a list of task ids"),
            ("issue: 463", "issue: a b", "an issue number"),
            ("title: Orders by channel", "title: 5", "needs a title"),
        ):
            with self.subTest(new=new):
                self.refused(changed(old, new), said)

    def test_text_that_is_no_definition_is_refused(self):
        self.refused("# Orders\n", "front matter")
        self.refused("---\nid: orders\n", "not closed")
        self.refused("---\n- a\n---\n", "must be a mapping")
        self.refused("---\nid: orders\ntitle: x\ntasks: []\n---\n", "at least one task")
        self.refused(changed("## Scope", "## Goal"), "is there twice")

    def test_a_control_character_is_refused(self):
        for text in ("\x1b[31m", "\x07", "\x9b"):
            with self.subTest(text=text):
                self.refused(changed("Add the column.", text), "control character")


class TestValidate(unittest.TestCase):
    def problems(self, text: str) -> str:
        return "\n".join(project_file.validate(parse(text)))

    def test_a_dependency_cycle(self):
        text = changed("    issue: 463\n", "    depends_on: [report]\n")
        self.assertIn("in a circle: report -> schema -> report", self.problems(text))
        itself = changed("    issue: 463\n", "    depends_on: [schema]\n")
        self.assertIn("in a circle: schema -> schema", self.problems(itself))

    def test_an_unknown_dependency(self):
        self.assertIn("depends on 'gone'", self.problems(changed("[schema]", "[gone]")))

    def test_a_task_twice(self):
        text = changed("- id: report", "- id: schema", changed("## Task: report", "## Out", DEFINITION))
        text = changed("## Out\n", "### Out\n", text)
        self.assertIn("task schema is there twice", self.problems(text))

    def test_a_section_without_done_when(self):
        text = changed("Done when: the migration runs both ways.", "It is done.")
        self.assertIn("task schema does not say `Done when`", self.problems(text))
        empty = changed("Done when: the migration runs both ways.", "Done when:")
        self.assertIn("task schema does not say `Done when`", self.problems(empty))
        line = "Done when: the migration runs both ways."
        fenced = changed(line, "```\n%s\n```" % line)
        self.assertIn("task schema does not say `Done when`", self.problems(fenced))

    def test_a_missing_section(self):
        head, _, tail = DEFINITION.partition("## Task: schema")
        text = head + tail[tail.index("## Task: report") :]
        self.assertIn("task schema has no `## Task: schema` section", self.problems(text))
        self.assertIn("`## Goal` is missing or empty", self.problems(changed("## Goal\n\nSee", "# See")))


class TestContentSha(unittest.TestCase):
    def sha(self, task: str, text: str = DEFINITION) -> str:
        found = parse(text)
        entry = found.task(task)
        assert entry is not None
        return project_file.content_sha(found, entry)

    def test_what_a_task_says_changes_its_digest_only(self):
        for old, new in (
            ("Add the column.", "Add the column twice."),
            ("title: Add the channel column", "title: Add it"),
            ("issue: 463", "issue: 9"),
            ("    issue: 463\n", "    issue: 463\n    budget_usd: 3\n"),
        ):
            with self.subTest(new=new):
                text = changed(old, new)
                self.assertNotEqual(self.sha("schema", text), self.sha("schema"))
                self.assertEqual(self.sha("report", text), self.sha("report"))
        self.assertNotEqual(self.sha("report", changed("[schema]", "[]")), self.sha("report"))

    def test_the_text_around_the_tasks_changes_every_digest(self):
        for old in ("See the orders", "The orders table", "The billing"):
            text = changed(old, old + " now")
            for task in ("schema", "report"):
                with self.subTest(old=old, task=task):
                    self.assertNotEqual(self.sha(task, text), self.sha(task))

    def test_max_parallel_is_not_part_of_it(self):
        """A confirmation has it beside the digest."""
        text = changed("max_parallel: 2", "max_parallel: 3")
        self.assertEqual(self.sha("schema", text), self.sha("schema"))


if __name__ == "__main__":
    unittest.main()
