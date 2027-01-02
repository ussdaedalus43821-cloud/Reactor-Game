"""
Tests for the NovaLang reference implementation and the reactor it drives.

Run with:  python3 -m unittest discover -s reference/tests -t . -v

These test the *reference* (Python) implementation. The shipping GDScript
interpreter is held to the same behaviour by tools/gen_conformance.py,
which records the expected output of a corpus of programs from this
implementation, and parity_check.gd, which replays them in Godot.
"""

import json
import re
import math
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import nova_evaluator as ev            # noqa: E402
import reactor_host as host            # noqa: E402
import reactor_physics as phys         # noqa: E402
from nova_lexer import NovaError, tokenize   # noqa: E402
from nova_parser import parse          # noqa: E402
from nova_vm import NovaVM             # noqa: E402


class Harness:
    """A VM plus the reactor host-function vocabulary, capturing everything
    the policy emits so tests can assert on it."""

    def __init__(self, source, seed=1, modules=None):
        self.events = []
        self.alarms = []
        self.calls = []
        self.modules = modules or {}
        self.vm = NovaVM(random.Random(seed),
                         module_reader=lambda p: self.modules.get(p))
        for name in host.HOST_FUNCTIONS:
            self.vm.register_function(name, self._make(name))
        self.ok = self.vm.eval(source)

    def _make(self, name):
        def fn(args):
            self.calls.append((name, list(args)))
            if name == "log":
                self.events.append(ev.text(args[0]) if args else "")
            elif name == "alarm":
                self.alarms.append((int(args[0]), ev.text(args[1])
                                    if len(args) > 1 else ""))
            elif name in ("scram", "meltdown", "victory"):
                self.events.append(ev.text(args[0]) if args else name.upper())
                if name == "scram":
                    self.vm.set_global("scram", True)
            return None
        return fn

    def tick(self, dt=0.05, faults=True, **inputs):
        self.events = []
        self.alarms = []
        self.calls = []
        ok = self.vm.tick(dt, inputs, faults)
        self.printed = self.vm.drain_output()
        return ok

    def g(self, name, fallback=None):
        return self.vm.get_global(name, fallback)


# ==========================================================================
# Lexer
# ==========================================================================

class TestLexer(unittest.TestCase):

    def kinds(self, src):
        return [(t.kind, t.value) for t in tokenize(src)][:-1]

    def test_numbers_strings_identifiers_and_operators(self):
        self.assertEqual(
            self.kinds('let x = 2.5e3 + "hi" != foo.bar[0]'),
            [("keyword", "let"), ("ident", "x"), ("op", "="),
             ("number", 2500.0), ("op", "+"), ("string", "hi"),
             ("op", "!="), ("ident", "foo"), ("op", "."), ("ident", "bar"),
             ("op", "["), ("number", 0.0), ("op", "]")])

    def test_both_comment_styles_are_stripped(self):
        self.assertEqual(self.kinds("1 # hash\n2 // slash\n3"),
                         [("number", 1.0), ("number", 2.0), ("number", 3.0)])

    def test_escape_sequences(self):
        self.assertEqual(tokenize(r'"a\nb\tc\"d\\e"')[0].value, 'a\nb\tc"d\\e')

    def test_two_char_operators_beat_one_char(self):
        self.assertEqual(self.kinds("a<=b>=c==d!=e"),
                         [("ident", "a"), ("op", "<="), ("ident", "b"),
                          ("op", ">="), ("ident", "c"), ("op", "=="),
                          ("ident", "d"), ("op", "!="), ("ident", "e")])

    def test_unterminated_string_reports_a_line(self):
        with self.assertRaises(NovaError) as ctx:
            tokenize('let a = 1\nlet b = "oops')
        self.assertIn("line 2", str(ctx.exception))

    def test_trailing_exponent_marker_is_not_swallowed(self):
        # "2e" is the number 2 followed by the identifier e, not an error.
        self.assertEqual(self.kinds("2e"), [("number", 2.0), ("ident", "e")])


# ==========================================================================
# Parser
# ==========================================================================

class TestParser(unittest.TestCase):

    def test_precedence_climbs_correctly(self):
        node = parse("let x = 1 + 2 * 3 < 4 and not false").statements[0]["expr"]
        self.assertEqual(node["k"], "binary")
        self.assertEqual(node["op"], "and")

    def test_named_function_desugars_to_a_let(self):
        stmt = parse("func f(a) { return a }").statements[0]
        self.assertEqual(stmt["k"], "let")
        self.assertEqual(stmt["name"], "f")
        self.assertEqual(stmt["expr"]["k"], "func")

    def test_brace_in_statement_position_is_a_block(self):
        stmt = parse("{ let a = 1 }").statements[0]
        self.assertEqual(stmt["k"], "block")

    def test_dict_and_list_literals(self):
        prog = parse('let d = { a: 1, "b": 2, [1+1]: 3 }  let l = [1, 2, 3,]')
        self.assertEqual(len(prog.statements[0]["expr"]["pairs"]), 3)
        self.assertEqual(len(prog.statements[1]["expr"]["items"]), 3)

    def test_postfix_chains(self):
        node = parse("let x = a.b[0](1).c").statements[0]["expr"]
        self.assertEqual(node["k"], "member")
        self.assertEqual(node["obj"]["k"], "call")

    def test_else_if_chains(self):
        stmt = parse("if a { } else if b { } else { }").statements[0]
        self.assertEqual(stmt["else"]["body"][0]["k"], "if")

    def test_the_shipped_policy_still_parses(self):
        with open(os.path.join(host.RULES_DIR, "reactor_rules.nova"),
                  encoding="utf-8") as fh:
            prog = parse(fh.read(), "reactor_rules.nova")
        self.assertEqual(prog.title, "CHERNOBYL-1")
        self.assertEqual(len(prog.rules), 22)
        # No xenon fault: the core models xenon-135 itself.
        self.assertEqual({f["name"] for f in prog.faults},
                         {"turbine_runback", "feedwater_failure",
                          "turbine_trip", "feedwater_total_loss", "rod_stuck"})

    def test_syntax_errors_report_a_line(self):
        with self.assertRaises(NovaError) as ctx:
            parse('reactor "t"\nrule r { when true then set = 3 }')
        self.assertIn("line 2", str(ctx.exception))


# ==========================================================================
# Evaluator: the imperative core
# ==========================================================================

class TestLanguage(unittest.TestCase):

    def run_src(self, src, seed=1, modules=None):
        h = Harness(src, seed, modules)
        self.assertTrue(h.ok, h.vm.error)
        return h

    def out(self, src, **kw):
        return self.run_src(src, **kw).vm.drain_output()

    def test_arithmetic_and_precedence(self):
        self.assertEqual(self.out("print(2 + 3 * 4, (2 + 3) * 4, 7 % 4, -2 + 1)"),
                         ["14 20 3 -1"])

    def test_comparison_and_short_circuit(self):
        self.assertEqual(
            self.out('print(1 < 2 and not (3 > 4), false and boom(), true or boom())'),
            ["true false true"])   # boom() is never evaluated either time

    def test_recursion(self):
        self.assertEqual(
            self.out("func fib(n) { if n < 2 { return n } "
                     "return fib(n-1) + fib(n-2) }  print(fib(20))"),
            ["6765"])

    def test_closures_capture_their_defining_scope(self):
        self.assertEqual(
            self.out("func counter() { let n = 0  "
                     "return func() { n = n + 1  return n } }  "
                     "let a = counter()  let b = counter()  "
                     "a() a() print(a(), b())"),
            ["3 1"])

    def test_while_break_continue(self):
        self.assertEqual(
            self.out("let s = 0  let i = 0  "
                     "while true { i = i + 1  if i > 10 { break } "
                     "if i % 2 == 0 { continue }  s = s + i }  print(s, i)"),
            ["25 11"])

    def test_lists(self):
        self.assertEqual(
            self.out('let l = [3, 1, 2]  append(l, 9)  l[0] = 7  '
                     'print(l, len(l), l[-1], slice(l, 1, 3))'),
            ["[7, 1, 2, 9] 4 9 [1, 2]"])

    def test_dicts(self):
        self.assertEqual(
            self.out('let d = { a: 1 }  d.b = 2  d["c"] = 3  '
                     'print(d, len(d), d.a, has(d, "z"), get(d, "z", 0))'),
            ['{a: 1, b: 2, c: 3} 3 1 false 0'])

    def test_nested_structures_print_with_quoted_strings(self):
        self.assertEqual(self.out('print([1, "two", [true, null]], {k: "v"})'),
                         ['[1, "two", [true, null]] {k: "v"}'])

    def test_types_and_conversion(self):
        # Only user-defined functions are first-class values; builtins and
        # host functions exist in call position only.
        self.assertEqual(
            self.out('func f() { }  print(type(1), type("s"), type([]), '
                     'type({}), type(null), type(f))'),
            ["number string list dict null func"])
        self.assertEqual(self.out('print(num("2.5"), int(2.9), str(3), bool(""))'),
                         ["2.5 2 3 false"])

    def test_string_builtins(self):
        self.assertEqual(
            self.out('print(upper("ab"), split("a,b", ","), '
                     'join(["a","b"], "-"), contains("abc", "b"))'),
            ["AB [\"a\", \"b\"] a-b true"])

    def test_number_formatting_is_exact(self):
        self.assertEqual(self.out("print(1, 1.5, 1/3, -0.25, 1000000)"),
                         ["1 1.5 0.333333 -0.25 1000000"])

    def test_deep_equality(self):
        self.assertEqual(
            self.out('print([1,[2]] == [1,[2]], {a:1} == {a:1}, '
                     '[1] == [1,2], 1 == "1")'),
            ["true true false false"])

    def test_division_by_zero_is_survivable(self):
        self.assertEqual(self.out("print(1 / 0, 1 % 0)"), ["0 0"])

    def test_unknown_identifier_is_an_error(self):
        h = Harness("print(nope)")
        self.assertFalse(h.ok)
        self.assertIn("unknown identifier", h.vm.error)

    def test_builtin_arity_is_checked(self):
        h = Harness("print(clamp(1))")
        self.assertFalse(h.ok)
        self.assertIn("clamp() needs 3", h.vm.error)

    def test_user_function_arity_is_checked(self):
        h = Harness("func f(a, b) { return a }  f(1)")
        self.assertFalse(h.ok)
        self.assertIn("takes 2 argument", h.vm.error)

    def test_runaway_recursion_is_an_error_not_a_crash(self):
        h = Harness("func f(n) { return f(n + 1) }  f(0)")
        self.assertFalse(h.ok)
        self.assertIn("call depth", h.vm.error)

    def test_infinite_loop_hits_the_step_budget(self):
        h = Harness("while true { }")
        self.assertFalse(h.ok)
        self.assertIn("step budget", h.vm.error)

    def test_index_out_of_range_is_an_error(self):
        h = Harness("let l = [1]  print(l[5])")
        self.assertFalse(h.ok)
        self.assertIn("out of range", h.vm.error)

    def test_calling_a_non_function_is_an_error(self):
        h = Harness("let x = 1  x()")
        self.assertFalse(h.ok)
        self.assertIn("cannot call a number", h.vm.error)

    def test_a_non_callable_binding_does_not_hide_a_host_function(self):
        """The reactor policy has both a `scram` latch variable and a
        `scram()` host function; call position must find the function."""
        h = Harness('let scram = false  scram("TRIP")')
        self.assertTrue(h.ok, h.vm.error)
        self.assertIn(("scram", ["TRIP"]), h.calls)

    def test_host_functions_are_callable_from_nova(self):
        h = Harness('log("hello")  alarm(2, "warn")')
        self.assertTrue(h.ok, h.vm.error)
        self.assertEqual(h.events, ["hello"])
        self.assertEqual(h.alarms, [(2, "warn")])

    def test_register_function_takes_arbitrary_host_callbacks(self):
        vm = NovaVM(random.Random(0))
        vm.register_function("core_temp", lambda args: 812.5)
        vm.register_function("shout", lambda args: ev.text(args[0]).upper())
        self.assertTrue(vm.eval('print(core_temp() + 1, shout("ok"))'), vm.error)
        self.assertEqual(vm.drain_output(), ["813.5 OK"])

    def test_gdscript_can_call_nova_functions(self):
        vm = NovaVM(random.Random(0))
        self.assertTrue(vm.eval("func add(a, b) { return a + b }"), vm.error)
        self.assertEqual(vm.call_function("add", [2.0, 40.0]), 42.0)
        self.assertIsNone(vm.call_function("missing", []))
        self.assertIn("no such function", vm.error)


# ==========================================================================
# Modules
# ==========================================================================

class TestModules(unittest.TestCase):

    MODULES = {
        "lib/util.nova": (
            'export func double(x) { return x * 2 }\n'
            'export let VERSION = 3\n'
            'let hidden = 99\n'),
        "lib/chain.nova": (
            'import "lib/util.nova" as u\n'
            'export func quad(x) { return u.double(u.double(x)) }\n'),
        "lib/loop_a.nova": 'import "lib/loop_b.nova"\nexport let a = 1\n',
        "lib/loop_b.nova": 'import "lib/loop_a.nova"\nexport let b = 2\n',
    }

    def vm(self):
        return NovaVM(random.Random(0), module_reader=self.MODULES.get)

    def test_aliased_import(self):
        vm = self.vm()
        self.assertTrue(vm.eval('import "lib/util.nova" as u\n'
                                'print(u.double(21), u.VERSION)'), vm.error)
        self.assertEqual(vm.drain_output(), ["42 3"])

    def test_bare_import_merges_exports(self):
        vm = self.vm()
        self.assertTrue(vm.eval('import "lib/util.nova"\nprint(double(4))'),
                        vm.error)
        self.assertEqual(vm.drain_output(), ["8"])

    def test_unexported_names_stay_private(self):
        vm = self.vm()
        self.assertFalse(vm.eval('import "lib/util.nova"\nprint(hidden)'))
        self.assertIn("unknown identifier", vm.error)

    def test_modules_may_import_modules(self):
        vm = self.vm()
        self.assertTrue(vm.eval('import "lib/chain.nova" as c\nprint(c.quad(3))'),
                        vm.error)
        self.assertEqual(vm.drain_output(), ["12"])

    def test_a_module_is_evaluated_once_and_cached(self):
        seen = []

        def reader(path):
            seen.append(path)
            return self.MODULES.get(path)

        vm = NovaVM(random.Random(0), module_reader=reader)
        self.assertTrue(vm.eval('import "lib/util.nova" as a\n'
                                'import "lib/util.nova" as b\n'
                                'print(a.VERSION + b.VERSION)'), vm.error)
        self.assertEqual(seen.count("lib/util.nova"), 1)

    def test_circular_imports_are_reported(self):
        vm = self.vm()
        self.assertFalse(vm.eval('import "lib/loop_a.nova"'))
        self.assertIn("circular import", vm.error)

    def test_a_missing_module_is_reported(self):
        vm = self.vm()
        self.assertFalse(vm.eval('import "nope.nova"'))
        self.assertIn("cannot read module", vm.error)


# ==========================================================================
# The reactor DSL layer
# ==========================================================================

class TestReactorDSL(unittest.TestCase):

    def test_params_may_reference_earlier_params(self):
        h = Harness('reactor "t"\nparams { a = 2.0  b = a * 3.0 }\n'
                    'rule r { when true then set x = b }')
        h.tick(t=0.0)
        self.assertEqual(h.g("x"), 6.0)

    def test_effects_reset_each_tick_unless_persistent(self):
        h = Harness('reactor "t"\n'
                    'effects { a = 1.0  b = 1.0 persistent }\n'
                    'rule r once { when true then set a = 9.0 set b = 9.0 }')
        h.tick(t=0.0)
        self.assertEqual(h.g("a"), 9.0)
        h.tick(t=0.05)
        self.assertEqual(h.g("a"), 1.0)     # reset
        self.assertEqual(h.g("b"), 9.0)     # persisted

    def test_held_requires_continuous_truth(self):
        h = Harness('reactor "t"\n'
                    'rule r { when held(hot, 0.2) then log("TRIPPED") }')
        for _ in range(3):
            h.tick(dt=0.1, t=0.0, hot=True)
        self.assertEqual(h.events, ["TRIPPED"])
        h.tick(dt=0.1, t=0.0, hot=False)
        h.tick(dt=0.1, t=0.0, hot=True)
        self.assertEqual(h.events, [])

    def test_edge_rules_fire_once_per_rising_edge(self):
        h = Harness('reactor "t"\nrule r edge { when x > 0 then log("UP") }')
        h.tick(t=0.0, x=1.0)
        self.assertEqual(h.events, ["UP"])
        h.tick(t=0.0, x=1.0)
        self.assertEqual(h.events, [])
        h.tick(t=0.0, x=0.0)
        h.tick(t=0.0, x=1.0)
        self.assertEqual(h.events, ["UP"])

    def test_once_rules_never_fire_twice(self):
        h = Harness('reactor "t"\nrule r once { when true then log("HI") }')
        h.tick(t=0.0)
        self.assertEqual(h.events, ["HI"])
        h.tick(t=0.0)
        self.assertEqual(h.events, [])

    def test_priority_orders_rule_execution(self):
        h = Harness('reactor "t"\n'
                    'rule low priority 1 { when true then set x = "low" }\n'
                    'rule high priority 9 { when true then set x = "high" }')
        h.tick(t=0.0)
        self.assertEqual(h.g("x"), "low")   # highest priority runs first

    def test_rule_bodies_accept_full_statements(self):
        h = Harness('reactor "t"\n'
                    'rule r { when true then '
                    '  let total = 0 '
                    '  let i = 0 '
                    '  while i < 4 { total = total + i  i = i + 1 } '
                    '  if total > 3 { log("SUM " + total) } }')
        h.tick(t=0.0)
        self.assertEqual(h.events, ["SUM 6"])

    def test_string_concatenation(self):
        h = Harness('reactor "t"\nrule r { when true then log("BANK " + b) }')
        h.tick(t=0.0, b="A")
        self.assertEqual(h.events, ["BANK A"])

    def test_fault_activates_applies_effects_and_clears(self):
        h = Harness('reactor "t"\n'
                    'params { fault_first_min_s = 1.0  fault_first_max_s = 1.0\n'
                    '         fault_gap_min_s = 99.0  fault_gap_max_s = 99.0 }\n'
                    'effects { load_frac = 1.0 }\n'
                    'fault trip weight 1 duration 0.5 label "TRIP" {\n'
                    '    set load_frac = 0.0\n}')
        t = 0.0
        seen = []
        for _ in range(40):
            t += 0.1
            h.tick(dt=0.1, t=t)
            seen.extend(h.events)
            if abs(t - 1.2) < 1e-9:
                self.assertEqual(h.g("load_frac"), 0.0)
            if abs(t - 2.0) < 1e-9:
                self.assertEqual(h.g("load_frac"), 1.0)   # auto-restored
        self.assertIn("ALARM: TRIP", seen)
        self.assertIn("TRIP CLEARED", seen)

    def test_host_overrides_beat_faults_and_reach_the_signals(self):
        h = Harness('reactor "t"\n'
                    'effects { flow_frac = 1.0 }\n'
                    'signals { low = flow_frac < 0.5 }\n'
                    'fault pump weight 1 duration 10 label "PUMP" {\n'
                    '    set flow_frac = 0.3\n}')
        h.vm.tick(0.05, {"t": 0.0}, False, {"flow_frac": 0.0})
        self.assertEqual(h.g("flow_frac"), 0.0)
        self.assertTrue(h.g("low"))           # the trip channel sees the valve
        h.vm.inject_fault("pump")
        h.vm.tick(0.05, {"t": 0.05}, False, {"flow_frac": 0.9})
        self.assertEqual(h.g("flow_frac"), 0.9)   # the operator beats the fault
        self.assertFalse(h.g("low"))
        h.vm.tick(0.05, {"t": 0.1}, False)
        self.assertEqual(h.g("flow_frac"), 0.3)   # hands off: the fault again

    def test_runtime_errors_in_a_rule_name_the_rule(self):
        h = Harness('reactor "t"\nrule bad { when true then set x = nope }')
        self.assertFalse(h.tick(t=0.0))
        self.assertIn("rule 'bad'", h.vm.error)


# ==========================================================================
# Physics
# ==========================================================================

class TestHardening(unittest.TestCase):
    """Behaviours the Nova_Lang specification pinned that the reference once got
    wrong (docs/spec/13- and 14-policy-*.md there, divergences D-030 to D-035),
    and the owner's limit on list size. None is in the recorded oracle."""

    def run_src(self, source):
        h = Harness(source)
        return h.ok, h.vm.error, h.vm.drain_output()

    def test_no_python_exception_on_non_finite_numbers(self):
        ok, err, out = self.run_src(
            "print(floor(1e400), round(-1e400), int(1e400), pow(0, -1), "
            "pow(-8, 1/3), pow(-1e200, 2))")
        self.assertTrue(ok, err)
        self.assertEqual(out, ["inf -inf inf inf nan inf"])

    def test_a_non_finite_index_or_count_is_an_error(self):
        for src in ("print([1][1e400])", "print(range(1e400))",
                    "print(slice([1], 0, 1e400))", "print(remove_at([1], 1e400))"):
            ok, err, _ = self.run_src(src)
            self.assertFalse(ok, src)
            self.assertEqual(err, "line 1: expected a finite number, got inf", src)

    def test_num_reads_one_grammar(self):
        ok, err, out = self.run_src(
            'print(num("2.5"), num(" 3 "), num("1e3"), num("inf"), num("nan"), '
            'num("1_0"), num("12abc"), num("0x10"), num(""))')
        self.assertTrue(ok, err)
        self.assertEqual(out, ["2.5 3 1000 0 0 0 0 0 0"])

    def test_names_and_keys_are_quoted_plainly(self):
        ok, err, _ = self.run_src('let d = {} print(d["it\'s"])')
        self.assertEqual(err, "line 1: dict has no key 'it's'")

    def test_an_error_in_a_signal_is_its_own(self):
        h = Harness("signals { s = nope }\nrule r { when true then log(1) }")
        self.assertFalse(h.vm.tick(0.05, {"t": 0.0}))
        self.assertEqual(h.vm.error, "line 1: unknown identifier 'nope'")

    def test_a_fault_with_an_unusable_duration_does_not_start(self):
        h = Harness("fault f duration nope { }")
        h.vm.tick(0.05, {"t": 0.0}, False)
        self.assertFalse(h.vm.inject_fault("f"))
        self.assertIsNone(h.vm.active_fault)
        h2 = Harness('fault f duration "long" { }')
        h2.vm.tick(0.05, {"t": 0.0}, False)
        self.assertFalse(h2.vm.inject_fault("f"))
        self.assertEqual(h2.vm.error, "expected a number, got string")

    def test_equal_priority_rules_keep_written_order(self):
        h = Harness('rule a priority 5 { when true then log("a") }\n'
                    'rule b priority 5 { when true then log("b") }\n'
                    'rule c priority 9 { when true then log("c") }\n'
                    'rule d priority 5 { when true then log("d") }')
        h.tick()
        self.assertEqual(h.events, ["c", "a", "b", "d"])

    def test_list_size_limit(self):
        ok, err, out = self.run_src("print(len(range(1000000)))")
        self.assertTrue(ok, err)
        self.assertEqual(out, ["1000000"])
        for src, want in (
                ("print(range(1000001))",
                 "line 1: a list cannot have more than 1000000 items"),
                ("print(range(1e12))",
                 "line 1: a list cannot have more than 1000000 items"),
                ("let a = range(500000) let b = range(500001) print(a + b)",
                 "a list cannot have more than 1000000 items"),
                ("let l = [1] let i = 0 while i < 30 { l = l + l  i = i + 1 }",
                 "a list cannot have more than 1000000 items"),
                ("let l = range(1000000) append(l, 1)",
                 "line 1: a list cannot have more than 1000000 items")):
            ok, err, _ = self.run_src(src)
            self.assertFalse(ok, src)
            self.assertEqual(err, want, src)

    def test_string_size_limit(self):
        d19 = 'let s = "x" let i = 0 while i < 19 { s = s + s  i = i + 1 }\n'   # 524,288
        ok, err, out = self.run_src(d19 + "let t = slice(s, 0, 475712)\nprint(len(s + t))")
        self.assertTrue(ok, err)
        self.assertEqual(out, ["1000000"])
        for src, want in (
                (d19 + "print(len(s + s))",
                 "a string cannot have more than 1000000 characters"),
                (d19 + 'print(len(join([s, s], "")))',
                 "line 2: a string cannot have more than 1000000 characters"),
                ("print(str(range(300000)))",
                 "line 1: a string cannot have more than 1000000 characters")):
            ok, err, _ = self.run_src(src)
            self.assertFalse(ok, src)
            self.assertEqual(err, want, src)

    def test_a_list_that_shares_its_parts_is_refused_not_expanded(self):
        src = "let l = [] let i = 0 while i < 40 { l = [l, l]  i = i + 1 }\nprint(str(l))"
        ok, err, out = self.run_src(src)       # must return at once, not run for ever
        self.assertFalse(ok)
        self.assertEqual(err, "line 2: a string cannot have more than 1000000 characters")
        self.assertEqual(out, [])


class TestPhysics(unittest.TestCase):

    def test_rod_worth_is_monotonic_and_cubic(self):
        prev = -1e9
        for pct in range(0, 101):
            w = phys.bank_worth_pcm(pct)
            self.assertGreater(w, prev)
            prev = w
        bottom = phys.bank_worth_pcm(10) - phys.bank_worth_pcm(0)
        top = phys.bank_worth_pcm(100) - phys.bank_worth_pcm(90)
        self.assertGreater(top, 50 * bottom)

    def test_rods_in_means_shutdown(self):
        r = phys.ReactorPhysics()
        for _ in range(2000):
            r.step(0.05, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0)
        self.assertLess(r.flux_percent_exact, phys.xm.from_decimal("0.001"))
        self.assertLess(abs(r.fuel_temp_exact - phys.T_COLD_C), 1)

    def test_reaches_a_stable_operating_point(self):
        # Kinetics and heat transfer alone; xenon keeps moving for hours.
        r = phys.ReactorPhysics(model_xenon=False)
        for _ in range(8000):
            r.step(0.05, 72.0, 72.0, 1.0, 1.0, 0.0, 0.0)
        flux_a, temp_a = r.flux_percent_exact, r.fuel_temp_exact
        for _ in range(2000):
            r.step(0.05, 72.0, 72.0, 1.0, 1.0, 0.0, 0.0)
        self.assertLess(abs(r.flux_percent_exact - flux_a), phys.xm.from_decimal("0.5"))
        self.assertLess(abs(r.fuel_temp_exact - temp_a), 1)
        self.assertGreater(r.flux_percent_exact, 50)
        self.assertLess(abs(r.reactivity_pcm), 20)

    def test_negative_temperature_feedback(self):
        self.assertLess(phys.doppler_reactivity_pcm(1000), 0)
        self.assertLess(phys.moderator_reactivity_pcm(1000), 0)

    def test_rk4_is_fourth_order(self):
        """Halving the step must cut the error by ~16x -- the check that the
        integrator really is RK4 and not a dressed-up Euler."""
        def run(dt, total=4.0):
            r = phys.ReactorPhysics(model_xenon=False)
            for _ in range(int(total / dt)):
                r.step(dt, 74.0, 74.0, 1.0, 1.0, 0.0, 0.0)
            return float(r.flux_percent_exact)

        ref = run(0.00125)
        e_coarse = abs(run(0.02) - ref)
        e_fine = abs(run(0.01) - ref)
        self.assertGreater(e_coarse, 0.0)
        self.assertGreater(e_coarse / max(e_fine, 1e-15), 8.0)

    def test_step_stays_finite_and_in_range_under_a_prompt_excursion(self):
        # Rods out with no flow and no load: nothing takes heat out, so the
        # fuel climbs past the old 12000 C ceiling. It must do so without
        # any value being held at a range limit.
        r = phys.ReactorPhysics()
        for _ in range(4000):
            r.step(0.05, 100.0, 100.0, 0.0, 0.0, 0.0, 0.0)
            self.assertGreaterEqual(r.flux_percent_exact, 0)
            self.assertGreaterEqual(r.fuel_temp_exact, phys.T_COLD_C)
        self.assertGreater(r.fuel_temp_exact, 12000)
        self.assertFalse(r.range_limited)

    # -- substeps and range limits ---------------------------------------

    # -- real PWR temperatures and boiling --------------------------------

    def test_full_power_runs_at_real_pwr_temperatures(self):
        # Near 100 % power: core coolant about 308.5 C, hot leg about 325 C,
        # fuel about 620 C, pressurizer 15.5 MPa, and no steam.
        r = phys.ReactorPhysics(model_xenon=False)
        for i in range(int(400 / 0.05)):
            rods = 72.0 * min(1.0, i * 0.05 / 60.0)
            r.step("0.05", rods, rods, 1, 1, 0, 0)
        flux = float(r.flux_percent_exact)
        self.assertGreater(flux, 95)
        self.assertLess(flux, 110)
        self.assertAlmostEqual(float(r.mod_temp_exact), 292 + flux / 6.06, delta=0.2)
        self.assertAlmostEqual(float(r.out_temp_exact), 292 + 2 * flux / 6.06, delta=0.5)
        self.assertAlmostEqual(float(r.fuel_temp_exact),
                               292 + flux / 6.06 + flux / 0.321, delta=2)
        self.assertAlmostEqual(float(r.pressure_exact), 15.5, delta=0.1)
        self.assertEqual(r.void_percent_exact, 0)

    def test_saturation_temperatures_follow_the_steam_tables(self):
        self.assertEqual(phys.tsat_w(15000000), 342160 * 10 ** 9)
        # 15.5 MPa, halfway between 15 and 16: 344.76 C
        self.assertEqual(phys.tsat_w(15500000), 344760 * 10 ** 9)
        self.assertEqual(phys.tsat_w(17200000),
                         phys.tsat_w(17000000) + (356990 - 352290) * 10 ** 9 // 5)

    def test_losing_the_heat_sink_boils_the_coolant_and_shuts_it_down(self):
        # At power with the turbine gone and no SCRAM: the coolant heats,
        # the pressure rises to the safety valves (17.2 MPa), the coolant
        # reaches saturation and boils, and the steam's negative reactivity
        # shuts the chain reaction down.
        r = phys.ReactorPhysics(model_xenon=False)
        for i in range(int(300 / 0.05)):
            rods = 72.0 * min(1.0, i * 0.05 / 60.0)
            r.step("0.05", rods, rods, 1, 1, 0, 0)
        peak_void = 0
        for _ in range(int(300 / 0.05)):
            r.step("0.05", 72, 72, 1, 0, 0, 0)
            peak_void = max(peak_void, r.void_percent_exact)
        self.assertGreater(peak_void, 10)
        self.assertEqual(float(r.pressure_exact), 17.2)
        sat = phys.tsat_w(17200000)
        self.assertEqual(r.mod_temp_exact, phys.Fraction(sat, phys.TW))
        self.assertLess(r.flux_percent_exact, 1)
        self.assertFalse(r.range_limited)

    def test_steam_is_negative_reactivity_and_cuts_heat_transfer(self):
        sat = phys.tsat_w(17200000)
        tm, void, _ = phys.coolant_state(sat + 10 * phys.TW)
        self.assertEqual(tm, sat)
        self.assertGreater(void, 0)
        self.assertLess(phys.void_upcm(void), 0)
        self.assertEqual(phys.void_upcm(phys.VOID_U), -12000 * phys.PCM_U)
        # All liquid below saturation; all steam past the latent heat.
        self.assertEqual(phys.coolant_state(sat - phys.TW)[1], 0)
        self.assertEqual(phys.coolant_state(sat + phys.BOIL_LATENT_W)[1], phys.VOID_U)

    def test_the_common_faults_do_not_boil_the_coolant(self):
        for flow, load in ((0.75, 1), (1, 0.5)):
            r = phys.ReactorPhysics(model_xenon=False)
            for i in range(int(300 / 0.05)):
                rods = 72.0 * min(1.0, i * 0.05 / 60.0)
                r.step("0.05", rods, rods, 1, 1, 0, 0)
            for _ in range(int(120 / 0.05)):
                r.step("0.05", 72, 72, flow, load, 0, 0)
                self.assertEqual(r.void_percent_exact, 0)

    def test_xenon_reaches_its_equilibrium_at_full_flux(self):
        # At 100 % flux, held, iodine and xenon settle at 1 (their
        # equilibrium), worth the full 2700 pcm.
        i = x = 0
        n_w = phys.NW
        for _ in range(int(3 * 3600 / 5)):
            i, x, held = phys.xenon_step(i, x, n_w, n_w, 5, 1)
            self.assertFalse(held)
        self.assertAlmostEqual(i / phys.XE_SCALE, 1.0, places=3)
        self.assertAlmostEqual(x / phys.XE_SCALE, 1.0, places=3)
        self.assertAlmostEqual(phys.xenon_worth_upcm(x) / phys.PCM_U, -2700,
                               delta=3)

    def test_xenon_peaks_after_a_trip(self):
        # From full-power equilibrium with the flux gone, iodine keeps
        # turning into xenon that nothing burns off: xenon rises to about
        # twice its equilibrium, then decays. Real plants peak about 9 to
        # 11 hours after a trip; at XENON_TIME_SCALE = 60 that is 9 to 11
        # minutes.
        i = x = phys.XE_SCALE
        best_x, best_t = x, 0
        for k in range(1, 40 * 60 + 1):
            i, x, _ = phys.xenon_step(i, x, 0, 0, 1, 1)
            if x > best_x:
                best_x, best_t = x, k
        self.assertGreater(best_t, 8 * 60)
        self.assertLess(best_t, 11 * 60)
        self.assertGreater(best_x / phys.XE_SCALE, 1.8)
        self.assertLess(x, best_x)

    def test_xenon_stays_accurate_at_very_high_flux(self):
        # At 10,000 times rated flux one Heun step would overshoot (and go
        # unstable past about 8,000 times); the step is split so that
        # h * rate <= 1/10. A fine reference gives x = 0.14623 after 0.05 s
        # from equilibrium.
        n_w = 10000 * phys.NW
        self.assertGreater(phys.xenon_split_count(
            n_w // 10 ** 6, n_w // 10 ** 6, 1, 20), 1)
        self.assertEqual(phys.xenon_split_count(
            phys.NW // 10 ** 6, phys.NW // 10 ** 6, 1, 20), 1)
        i, x, held = phys.xenon_step(phys.XE_SCALE, phys.XE_SCALE, n_w, n_w, 1, 20)
        self.assertFalse(held)
        self.assertAlmostEqual(x / phys.XE_SCALE, 0.14623, delta=0.002)

    def test_every_golden_frame_carries_every_field_godot_compares(self):
        # parity_check.gd compares these keys on every reactor and fault
        # frame; a frame without one raises a script error there instead of
        # a clean failure (PR 13 and PR 15 each missed one in one builder).
        import json
        path = os.path.join(os.path.dirname(host.__file__), "..", "godot",
                            "scripts", "nova", "conformance.json")
        gd = os.path.join(os.path.dirname(host.__file__), "..", "godot",
                          "scripts", "nova", "parity_check.gd")
        with open(gd, encoding="utf-8") as fh:
            text = fh.read()
        start = text.index("func _compare_frame(")
        block = text[start:text.index("]:", start)]
        keys = set(re.findall(r'"([a-z_]+)"', block))
        self.assertIn("void_pct", keys)
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        traces = [doc["reactor_trace"]] + doc["fault_traces"]
        for trace in traces:
            for frame in trace["frames"]:
                missing = keys - set(frame)
                self.assertFalse(missing, "frame %s lacks %s" % (frame["i"], missing))

    def test_check_shifts_excuses_only_a_trip_caused_by_a_full_loss(self):
        import importlib.util
        path = os.path.join(os.path.dirname(host.__file__), "..", "tools",
                            "check_shifts.py")
        spec = importlib.util.spec_from_file_location("check_shifts", path)
        cs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cs)
        base = {"errors": [], "meltdown": False}
        trip = ("AUTO SCRAM -- TURBINE TRIP", ["TURBINE TRIP"])
        self.assertTrue(cs.excused(dict(base, trips=[trip])))
        # The full loss came after an unrelated SCRAM: not excused.
        self.assertFalse(cs.excused(dict(base, trips=[
            ("MANUAL SCRAM", []), trip])))
        # A control-logic fault or a meltdown is never excused.
        self.assertFalse(cs.excused(dict(base, trips=[trip],
                                         errors=["CONTROL LOGIC FAULT -- x"])))
        self.assertFalse(cs.excused(dict(base, trips=[trip], meltdown=True)))
        # A trip whose fault had not struck yet is not excused either.
        self.assertFalse(cs.excused(dict(base, trips=[
            ("AUTO SCRAM -- TURBINE TRIP", [])])))

    def test_xenon_timing_is_a_labelled_stand_in(self):
        self.assertEqual(phys.XENON_TIME_SCALE, 60)
        with open(phys.__file__, encoding="utf-8") as fh:
            self.assertIn("XENON_TIME_SCALE (S = 60) IS A TEMPORARY STAND-IN",
                          fh.read())

    def test_xenon_builds_during_a_shift_at_power(self):
        # Rods ramped to 72 % and left there: xenon builds and pulls the
        # power down, so the operator has to withdraw rods to hold it.
        r = phys.ReactorPhysics()
        peak = 0.0
        for k in range(int(900 / 0.05)):
            rods = 72.0 * min(1.0, k * 0.05 / 60.0)
            r.step("0.05", rods, rods, 1, 1, 0, 0)
            peak = max(peak, r.flux_percent)
        self.assertLess(r.xenon_worth_pcm, -1000)
        self.assertLess(r.flux_percent, peak / 10)
        self.assertFalse(r.range_limited)

    def test_extra_xenon_from_the_rules_adds_to_the_core(self):
        a = phys.ReactorPhysics()
        b = phys.ReactorPhysics()
        a.step("0.05", 50, 50, 1, 1, 0, 0)
        b.step("0.05", 50, 50, 1, 1, -20, 0)
        self.assertEqual(a.reactivity_pcm - b.reactivity_pcm, 20)

    def test_a_long_step_equals_that_many_short_ones(self):
        # step(5) runs as 100 substeps of 0.05 s, so it lands exactly where
        # 100 calls of step(0.05) do, digit for digit.
        a = phys.ReactorPhysics()
        b = phys.ReactorPhysics()
        for _ in range(40):
            a.step("5", 72, 72, 1, 1, 0, 0)
            self.assertEqual(a.last_substeps, 100)
        for _ in range(4000):
            b.step("0.05", 72, 72, 1, 1, 0, 0)
        self.assertEqual((a.stored, a.rem), (b.stored, b.rem))
        self.assertEqual((a.iodine, a.xenon), (b.iodine, b.xenon))
        self.assertGreater(a.xenon, 0)
        self.assertFalse(a.range_limited)

    def test_state_at_a_5_s_step_fits_64_bits(self):
        # Genesis's stress case: at dt = 5 s the old single RK4 step blew up,
        # dn passed the GDScript wide integer on step 33 and stored C2/C4
        # wrapped at 2^63 on step 36.
        r = phys.ReactorPhysics(model_xenon=False)
        for _ in range(60):
            r.step("5", 72, 72, 1, 1, 0, 0)
            self.assertLess(max(abs(v) for v in r.stored + r.rem), 2 ** 63)
        self.assertGreater(r.flux_percent_exact, 50)
        self.assertLess(r.flux_percent_exact, 200)

    @staticmethod
    def _hot_core(fuel_c):
        """A core at 100 % power with the fuel at fuel_c degC."""
        r = phys.ReactorPhysics()
        y = r._working()
        y[0] = phys.NW
        y[7] = fuel_c * phys.TW
        r._store(y)
        return r

    def test_hot_trips_split_to_the_exact_count(self):
        # Right after a trip from fuel at 1661 C the stability test needs
        # about 4.4 parts per 0.05 s step: it gets 5, not the 8 that halving
        # would give.
        r = phys.ReactorPhysics()
        for i in range(2400):
            rods = 72.0 * min(1.0, i * 0.05 / 60.0)
            r.step("0.05", rods, rods, 1, 1, 0, 0)
        y = r._working()
        y[7] = 1661 * phys.TW
        r._store(y)
        counts = []
        for _ in range(200):
            r.step("0.05", 0, 0, 1, 1, 0, 0)
            counts.append(r.last_substeps)
        self.assertEqual(max(counts), 5)
        self.assertLess(sum(counts) / len(counts), 5)

    def test_a_stiff_state_is_split_and_stays_accurate(self):
        # At 50000 C the Doppler feedback is so negative that one 0.05 s RK4
        # step is unstable. The step splits, and the result agrees with a
        # run 100 times finer to better than one part in a million.
        coarse = self._hot_core(50000)
        fine = self._hot_core(50000)
        coarse.step("0.05", 0, 0, 1, 1, 0, 0)
        self.assertGreater(coarse.last_substeps, 1)
        for _ in range(39):
            coarse.step("0.05", 0, 0, 1, 1, 0, 0)
        for _ in range(4000):
            fine.step("0.0005", 0, 0, 1, 1, 0, 0)
        for get in (lambda r: r.flux_percent_exact, lambda r: r.fuel_temp_exact):
            self.assertLess(abs(get(coarse) - get(fine)),
                            abs(get(fine)) / 1000000)
        self.assertFalse(coarse.range_limited)

    def test_normal_operation_splits_at_most_six_ways(self):
        # At LAMBDA_STAR = 0.001 s a plant at power never splits a step. One
        # with the rods in splits each 0.05 s step into 4 when cold, and up
        # to 6 right after a trip from hot fuel, whose Doppler feedback makes
        # the reactivity more negative still. Splits are to the exact count
        # the stability test needs, not the next power of two.
        r = phys.ReactorPhysics()
        for i in range(3000):
            rods = 74.0 * min(1.0, i / 800.0)
            r.step("0.05", rods, rods, 1, 1, 0, 0)
            self.assertLessEqual(r.last_substeps, 4)
            if r.flux_percent_exact > 10:
                self.assertEqual(r.last_substeps, 1)
        for _ in range(200):
            r.step("0.05", 0, 0, 1, 1, 0, 0)
            self.assertLessEqual(r.last_substeps, 6)

    def test_a_state_loaded_above_the_limits_is_held_first(self):
        # Genesis's case: a test that starts the core outside the limits.
        # The state is held at the limits before any arithmetic touches it.
        r = phys.ReactorPhysics()
        y = r._working()
        y[0] = 10 * phys.N_LIMIT_W
        y[7] = 2 * phys.T_LIMIT_W
        r._store(y)
        r.step("0.05", 100, 100, 0, 0, 0, 0)
        self.assertTrue(r.range_limited)
        self.assertLess(max(abs(v) for v in r.stored + r.rem), 2 ** 63)
        self.assertLessEqual(r.fuel_temp_exact * phys.TW, phys.T_LIMIT_W)

    def test_the_range_backstop_holds_and_reports(self):
        # Pushed past the limits on purpose (1e5 n, 99000 C, no cooling):
        # values are held at the limit, nothing overflows, and the flag is
        # set. A normal run never gets near this.
        r = phys.ReactorPhysics()
        y = r._working()
        y[0] = phys.N_LIMIT_W
        for i in range(1, 7):
            y[i] = 0
        y[7] = 99000 * phys.TW
        r._store(y)
        r.step("0.05", 100, 100, 0, 0, 0, 0)
        self.assertTrue(r.range_limited)
        self.assertLessEqual(r.fuel_temp_exact * phys.TW, phys.T_LIMIT_W)
        self.assertLess(max(abs(v) for v in r.stored + r.rem), 2 ** 63)
        r.reset()
        self.assertFalse(r.range_limited)

    def test_rod_drive_is_rate_limited_and_stuck_rods_do_not_move(self):
        pos = phys.drive_rod(0, 100, phys.PHYSICS_DT, False)
        self.assertEqual(pos, phys.MAX_ROD_RATE_PCT_S * phys.PHYSICS_DT)
        self.assertEqual(phys.drive_rod(40, 100, phys.PHYSICS_DT, True), 40)
        self.assertEqual(phys.drive_rod(40, phys.xm.from_decimal("40.2"),
                                        phys.PHYSICS_DT, False),
                         phys.xm.from_decimal("40.2"))

    def test_decay_heat_follows_way_wigner(self):
        # Percent of rated power after a trip from 100 %: about 6 % at once,
        # 1.5 % at ten minutes, 1 % at an hour, 0.7 % at four hours.
        def pct(seconds):
            return float(phys.decay_heat_pct(100, seconds * 1000))
        self.assertAlmostEqual(pct(0), 6.02, places=2)
        self.assertAlmostEqual(pct(600), 1.53, places=2)
        self.assertAlmostEqual(pct(3600), 1.01, places=2)
        self.assertAlmostEqual(pct(4 * 3600), 0.72, places=2)
        prev = pct(0)
        for ms in range(50, 20000, 50):
            now = float(phys.decay_heat_pct(100, ms))
            self.assertLess(now, prev)
            prev = now
        # It scales with the power at the trip and is zero for none.
        self.assertEqual(phys.decay_heat_pct(50, 60000) * 2,
                         phys.decay_heat_pct(100, 60000))
        self.assertEqual(phys.decay_heat_pct(0, 60000), 0)

    def test_iroot5_is_exact(self):
        for v in (0, 1, 31, 32, 33, 10 ** 60 - 1, 10 ** 60, 10 ** 63 // 7):
            r = phys.iroot5(v)
            self.assertLessEqual(r ** 5, v)
            self.assertGreater((r + 1) ** 5, v)

    def test_post_scram_power_tracks_the_real_generation_time(self):
        # LAMBDA_STAR is a stand-in (0.001 s) for the real 0.00002 s. This
        # measures the gap instead of assuming it: both cores run the same
        # rod program, a 60 s ramp to 72 %, a hold to 300 s so the plant has
        # settled (the coolant's time constant is about 10 s), then all rods
        # in, and flux is compared 1, 5, 10 and 30 s after the trip.
        #   * kinetics alone (no xenon): within 3 % (measured 0.5, 0.2, 0.1
        #     and 0.1 %).
        #   * with xenon, as a fraction of the flux just before the trip:
        #     within 3 % (measured 0.2 to 1.3 %). The raw flux differs more
        #     (about 6 %), because the startup excursion is far sharper at
        #     the real value and leaves a little more xenon behind; that is
        #     the fast-rod-pull limitation in docs/ARCHITECTURE.md.
        def run(generation_time, xenon):
            r = phys.ReactorPhysics(generation_time, model_xenon=xenon)
            for i in range(6000):
                rods = 72.0 * min(1.0, i * 0.05 / 60.0)
                r.step("0.05", rods, rods, 1, 1, 0, 0)
            before = r.flux_percent_exact
            out = []
            for i in range(1, 601):
                r.step("0.05", 0, 0, 1, 1, 0, 0)
                if i in (20, 100, 200, 600):
                    out.append(r.flux_percent_exact / before)
            return out
        three = phys.xm.from_decimal("0.03")
        for xenon in (False, True):
            real = run(phys.LAMBDA_STAR_REAL, xenon)
            stand_in = run(phys.LAMBDA_STAR, xenon)
            for got, want in zip(stand_in, real):
                self.assertLess(abs(got - want) / want, three)
        # The old 0.01 s stand-in is 6.5 % off 1 s after the trip (37 % at
        # 0.5 s), so the test can tell a poor stand-in from a good one.
        old = run("0.01", False)
        real = run(phys.LAMBDA_STAR_REAL, False)
        self.assertGreater(abs(old[0] - real[0]) / real[0],
                           phys.xm.from_decimal("0.05"))

# ==========================================================================
# The reference reactor host
# ==========================================================================

class TestReactorHost(unittest.TestCase):

    def session(self, seed=5):
        return host.Session(host.DEFAULT_RULES, seed)

    def reply(self, sess, obj):
        return json.loads(sess.handle_line(json.dumps(obj)))

    def test_the_shipped_policy_loads_without_error(self):
        sim = host.ReactorHost(seed=1)
        self.assertEqual(sim.error, "")
        self.assertEqual(sim.vm.describe()["title"], "CHERNOBYL-1")

    def test_hello_advertises_the_contract(self):
        r = self.reply(self.session(), {"cmd": "hello"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["proto"], host.PROTO_VERSION)
        self.assertEqual(r["dt"], float(phys.PHYSICS_DT))
        self.assertEqual(r["grid"], host.GRID_N)

    def test_tick_advances_time_and_returns_history(self):
        s = self.session()
        r = self.reply(s, {"cmd": "tick", "steps": 10, "rod_target_a": 50,
                           "rod_target_b": 50})
        self.assertEqual(r["t"], 10 * float(phys.PHYSICS_DT))
        self.assertEqual(len(r["history"]), 10)
        self.assertEqual(r["peak"]["n"], host.GRID_N)

    def test_malformed_frames_do_not_kill_the_session(self):
        s = self.session()
        self.assertFalse(json.loads(s.handle_line("{{{"))["ok"])
        self.assertFalse(json.loads(s.handle_line("[1,2,3]"))["ok"])
        self.assertFalse(self.reply(s, {"cmd": "nope"})["ok"])
        self.assertTrue(self.reply(s, {"cmd": "hello"})["ok"])
        self.assertIsNone(s.handle_line("   "))

    def test_steps_are_clamped(self):
        r = self.reply(self.session(), {"cmd": "tick", "steps": 100000})
        self.assertEqual(len(r["history"]), host.MAX_STEPS_PER_TICK)

    def test_operator_scram_latches_and_slams_the_rods_in(self):
        s = self.session()
        self.reply(s, {"cmd": "tick", "steps": 60, "rod_target_a": 70,
                       "rod_target_b": 70})
        r = self.reply(s, {"cmd": "tick", "steps": 1, "rod_target_a": 70,
                           "rod_target_b": 70, "scram": True})
        self.assertTrue(r["scram"])
        self.assertEqual(r["rod_a"], 0.0)
        self.assertEqual(r["state"], "SCRAM")
        self.assertIn("MANUAL SCRAM INITIATED", r["events"])
        r = self.reply(s, {"cmd": "tick", "steps": 20, "rod_target_a": 90,
                           "rod_target_b": 90})
        self.assertEqual(r["rod_target_a"], 0.0)

    def test_flux_high_trip_fires_on_a_runaway_pull(self):
        s = self.session()
        r = {}
        for _ in range(60):
            r = self.reply(s, {"cmd": "tick", "steps": 10,
                               "rod_target_a": 100, "rod_target_b": 100})
            if r["scram"]:
                break
        self.assertTrue(r["scram"], "yanking both banks out must auto-trip")

    def test_rod_drives_come_back_after_the_cooldown(self):
        s = self.session()
        self.reply(s, {"cmd": "tick", "steps": 40, "rod_target_a": 60,
                       "rod_target_b": 60})
        r = self.reply(s, {"cmd": "tick", "steps": 1, "scram": True})
        self.assertTrue(r["scram"])
        cooldown = int(600.0 / phys.PHYSICS_DT / host.MAX_STEPS_PER_TICK) + 2
        for _ in range(cooldown):
            r = self.reply(s, {"cmd": "tick", "steps": host.MAX_STEPS_PER_TICK,
                               "faults": False})
            if not r["scram"]:
                break
        self.assertFalse(r["scram"], "the trip should clear after cooldown")

    def test_same_seed_gives_the_same_run(self):
        def run(seed):
            s = self.session(seed)
            out = []
            for _ in range(120):
                out.extend(self.reply(s, {"cmd": "tick", "steps": 20,
                                          "rod_target_a": 60,
                                          "rod_target_b": 60})["events"])
            return out
        self.assertEqual(run(11), run(11))

    def test_reset_returns_the_plant_to_cold_shutdown(self):
        s = self.session()
        self.reply(s, {"cmd": "tick", "steps": 60, "rod_target_a": 80,
                       "rod_target_b": 80})
        r = self.reply(s, {"cmd": "reset", "seed": 1})
        self.assertEqual(r["t"], 0.0)
        self.assertEqual(r["rod_a"], 0.0)
        self.assertFalse(r["scram"])
        self.assertEqual(r["fuel_temp_c"], float(phys.T_COLD_C))

    def test_quit_stops_the_session(self):
        s = self.session()
        self.assertTrue(self.reply(s, {"cmd": "quit"})["bye"])
        self.assertFalse(s.alive)

    def test_selftest_entry_point_runs(self):
        result = host.selftest(seconds=20.0, seed=3)
        self.assertTrue(result["ok"])
        self.assertGreater(result["realtime_factor"], 1.0)

    def test_stuck_rod_seizes_the_announced_bank_from_its_first_tick(self):
        for seed in range(8):
            sim = host.ReactorHost(seed=seed)
            sim.advance(10, 50.0, 50.0, False, False)
            sim.vm.inject_fault("rod_stuck")
            snap = sim.advance(1, 50.0, 50.0, False, False)
            seized = [e for e in snap["events"] if e.endswith("DRIVE SEIZED")]
            self.assertEqual(seized, ["BANK %s DRIVE SEIZED" % snap["stuck_bank"]])

    # -- direct plant trips ------------------------------------------------

    @staticmethod
    def _plant_at(rods, seconds=120.0, hold_flux=None):
        """A plant brought up on a 60 s rod ramp to `rods` % with the random
        fault injector off. With hold_flux, the rods are then nudged to hold
        that flux (as a player does against xenon); otherwise they stay put.
        Returns (sim, snap, rod position)."""
        sim = host.ReactorHost(seed=1)
        snap = sim.snapshot()
        dt = float(phys.PHYSICS_DT)
        target = 0.0
        for i in range(int(seconds / dt)):
            if i * dt < 60.0 or hold_flux is None:
                target = rods * min(1.0, i * dt / 60.0)
            else:
                target += 0.01 * (hold_flux - snap["flux_pct"]) * dt
            snap = sim.advance(1, target, target, False, False)
        return sim, snap, target

    def _trip_time(self, sim, fault, rods, within_s):
        """Force `fault` and return the seconds until the plant scrams and
        the events of that step, or (None, []) if it never does."""
        sim.vm.inject_fault(fault)
        dt = float(phys.PHYSICS_DT)
        for i in range(int(within_s / dt)):
            snap = sim.advance(1, rods, rods, False, False)
            if snap["scram"]:
                return (i + 1) * dt, snap["events"]
        return None, []

    def test_loss_of_coolant_flow_at_full_power_scrams(self):
        sim, snap, rods = self._plant_at(72.0, 180.0, hold_flux=100.0)
        self.assertGreater(snap["flux_pct"], 95.0)
        self.assertFalse(snap["scram"])
        took, events = self._trip_time(sim, "feedwater_total_loss", rods, 2.0)
        self.assertIsNotNone(took, "losing coolant flow at full power must scram")
        self.assertLessEqual(took, 1.0)
        self.assertIn("AUTO SCRAM -- LOSS OF COOLANT FLOW", events)

    def test_turbine_trip_at_full_power_scrams(self):
        sim, snap, rods = self._plant_at(72.0, 180.0, hold_flux=100.0)
        self.assertGreater(snap["flux_pct"], 95.0)
        self.assertFalse(snap["scram"])
        took, events = self._trip_time(sim, "turbine_trip", rods, 2.0)
        self.assertIsNotNone(took, "a turbine trip at full power must scram")
        self.assertLessEqual(took, 1.0)
        self.assertIn("AUTO SCRAM -- TURBINE TRIP", events)

    def test_plant_trips_stay_disarmed_at_low_power(self):
        # Below the 10 % arming level a flow loss or a turbine trip is no
        # danger to the core, so neither scrams a plant that is barely on.
        for fault in ("feedwater_total_loss", "turbine_trip"):
            sim, snap, _ = self._plant_at(60.0, seconds=60.0)
            self.assertLess(snap["flux_pct"], 10.0)
            took, _ = self._trip_time(sim, fault, 60.0, 5.0)
            self.assertIsNone(took, fault + " must not scram a plant below 10 %")

    def test_plant_trips_do_not_need_a_second_channel(self):
        # The regression: with loss of flow in the 2-of-4 vote, flux fell
        # under the old 50 % arming level before any other channel agreed,
        # and the plant never tripped. Nothing but the flow signal is high
        # on the trip tick here.
        sim, _, rods = self._plant_at(72.0, 180.0, hold_flux=100.0)
        g = sim.vm.get_global
        sim.vm.inject_fault("feedwater_total_loss")
        snap = sim.advance(1, rods, rods, False, False)
        self.assertTrue(snap["scram"])
        self.assertEqual(g("trip_votes"), 0)

    def test_partial_faults_at_full_power_can_be_ridden_out(self):
        # The common faults shrink the heat sink without taking it away: at
        # full power, with the rods left where they are, the plant must run
        # through the whole fault without a trip.
        for fault, duration_s in (("turbine_runback", 120.0),
                                  ("feedwater_failure", 45.0)):
            sim, snap, rods = self._plant_at(72.0, 180.0, hold_flux=100.0)
            self.assertGreater(snap["flux_pct"], 95.0)
            took, events = self._trip_time(sim, fault, rods, duration_s + 5.0)
            self.assertIsNone(took, "%s at full power must not scram (%s)"
                              % (fault, events))

    def test_full_losses_are_rarer_than_partial_ones(self):
        with open(os.path.join(host.RULES_DIR, "reactor_rules.nova"),
                  encoding="utf-8") as fh:
            faults = {f["name"]: f for f in
                      parse(fh.read(), "reactor_rules.nova").faults}
        for full, partial in (("turbine_trip", "turbine_runback"),
                              ("feedwater_total_loss", "feedwater_failure")):
            self.assertLess(faults[full]["weight"] * 10,
                            faults[partial]["weight"])
        # With the xenon fault gone, 0.0375 each keeps a pick a full loss
        # as often as before (0.10 out of 4.10 then).
        total = sum(f["weight"] for f in faults.values())
        full_share = (faults["turbine_trip"]["weight"]
                      + faults["feedwater_total_loss"]["weight"]) / total
        self.assertAlmostEqual(full_share, 0.10 / 4.10, places=3)

    def test_a_rule_that_reads_dt_runs_without_an_error(self):
        # The host used to pass dt to NovaLang as a Fraction, which it has no
        # type for, so any rule reading dt failed every tick. auto_regulate
        # reads dt; switch the autopilot on and run a minute.
        sim = host.ReactorHost(seed=1)
        sim.vm.set_global("auto_rod_control", 1.0)
        events = []
        for _ in range(1200):
            snap = sim.advance(1, 50.0, 50.0, False, False)
            events.extend(snap["events"])
        self.assertEqual(sim.error, "")
        self.assertFalse([e for e in events if "CONTROL LOGIC FAULT" in e])

    def test_the_range_backstop_is_reported_once(self):
        sim = host.ReactorHost(seed=1)
        r = sim.physics
        y = r._working()
        y[0] = phys.N_LIMIT_W
        for i in range(1, 7):
            y[i] = 0
        y[7] = 99000 * phys.TW
        r._store(y)
        snap = sim.advance(1, 100.0, 100.0, False, False)
        self.assertIn(host.RANGE_LIMIT_EVENT, snap["events"])
        snap = sim.advance(1, 100.0, 100.0, False, False)
        self.assertNotIn(host.RANGE_LIMIT_EVENT, snap["events"])

    def test_validate_reports_the_policy(self):
        d = host.validate(host.DEFAULT_RULES)
        self.assertTrue(d["ok"])
        self.assertIn("operator_scram", d["rules"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
