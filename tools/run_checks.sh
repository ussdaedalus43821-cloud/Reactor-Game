#!/usr/bin/env bash
# Everything that can be verified without opening Godot.
#
#   unit tests        the NovaLang reference: lexer, parser, evaluator,
#                     modules, the reactor DSL, the physics, the host
#   check_parity.py   the shipping GDScript and the reference describe the
#                     same language, and the conformance goldens are fresh
#   check_project.py  the Godot project is structurally sound, Python-free,
#                     and every .nova policy parses
#   --selftest        a headless five-minute reactor run
#   check_shifts.py   six 15-minute shifts with faults on: none lost, except to a rare full loss
#
# The one thing this cannot do is run GDScript. For that:
#   godot --headless --path godot --script res://scripts/nova/parity_check.gd
#   godot --headless --path godot --script res://scripts/nova/corpus_check.gd
# (the second replays the policy dialect's specification corpus, copied from the Nova_Lang
# repository into godot/scripts/nova/policy_corpus/ by its tools/export_policy_corpus.py.)
set -euo pipefail
cd "$(dirname "$0")/.."

echo "== reference unit tests ===================================="
python3 -m unittest discover -s reference/tests -t . -q

echo
echo "== reference <-> gdscript parity ==========================="
python3 tools/check_parity.py

echo
echo "== godot project structure ================================="
python3 tools/check_project.py

echo
echo "== novalang policies ======================================="
python3 reference/reactor_host.py --validate --rules reactor_rules.nova \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print("  reactor_rules.nova:", d["title"], "--", len(d["rules"]), "rules,", len(d["faults"]), "faults")'

echo
echo "== headless reactor run ===================================="
python3 reference/reactor_host.py --selftest --seconds 300 \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print("  %.0fx realtime, %s us/step, final state %s" % (d["realtime_factor"], d["us_per_step"], d["final"]["state"])); [print("   ", e) for e in d["events"]]'

echo
echo "== six full shifts, faults on ================================"
python3 tools/check_shifts.py

echo
echo "all checks passed"
