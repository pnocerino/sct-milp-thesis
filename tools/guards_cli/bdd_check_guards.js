/*
 * bdd_check_guards.js - check on the BDDs of a guard file that already exists (frozen or canonical guards of V2).
 *
 * usage: jjs -cp <Supremica.jar> bdd_check_guards.js -- <NAME.wmod> <guards.xls> <out.json>
 *                                                      [--algorithm MONOLITHICBDD|PARTITIONBDD] [--derive <tasks.json>]
 * S_A = BDD synthesis NONBLOCKING_CONTROLLABLE of NAME.wmod (closed loop: reachable inside the supervisor). The rows
 * of guards.xls (tab-separated, columns "Edge <source, event, target>", "Automaton", "Guard expression") are read as
 * written and checked by bdd_lib.js: closed loop of the module with the guards = S_A (same states, same enabled
 * events in every state), no blocking state. No guard is generated here, so the text of the file is not changed.
 * --derive: V4 check on the BDDs of the same supervisor S_A (bdd_lib.js Model.derive on its closed loop; tasks
 * [{task, start, plant, initial, completed}] of the single-execution tasks): pairs SD / SS in "derive". V4 is computed
 * here and not in export_guards.js because any change to that script changes the text of the canonical guards.
 * Check 4 (blocking exists), "blocking_exit": the events e with a transition of the uncontrolled system (R, without
 * guards) from a state of the closed loop CL of S_A to a state outside CL, split into controllable and uncontrollable.
 * A successor of a state of CL is outside CL iff it is outside the supervisor, so a controllable exit exists iff a
 * state outside S_A is reachable, i.e. (S_A = S_B) iff a blocking state is reachable; an uncontrollable exit would
 * contradict the controllability of S_A. It replaces the count of the reachable states of the uncontrolled system.
 */

var File = Java.type("java.io.File");
var System = Java.type("java.lang.System");
var Files = Java.type("java.nio.file.Files");
var SAXModuleMarshaller = Java.type("net.sourceforge.waters.model.marshaller.SAXModuleMarshaller");
var ModuleSubjectFactory = Java.type("net.sourceforge.waters.subject.module.ModuleSubjectFactory");
var CompilerOperatorTable = Java.type("net.sourceforge.waters.model.compiler.CompilerOperatorTable");
var ExtendedAutomata = Java.type("org.supremica.automata.ExtendedAutomata");
var BDDExtendedSynthesizer = Java.type("org.supremica.automata.BDD.EFA.BDDExtendedSynthesizer");
var EditorSynthesizerOptions = Java.type("org.supremica.automata.algorithms.EditorSynthesizerOptions");
var SynthesisType = Java.type("org.supremica.automata.algorithms.SynthesisType");
var SynthesisAlgorithm = Java.type("org.supremica.automata.algorithms.SynthesisAlgorithm");
var StandardCharsets = Java.type("java.nio.charset.StandardCharsets");

var HERE = new File(__FILE__).getAbsoluteFile().getParentFile();
load(new File(HERE, "bdd_lib.js").getPath());
load(new File(HERE, "bdd_exact.js").getPath());

function fail(msg) { System.err.println("ERROR: " + msg); exit(2); }
var args = arguments;
if (args.length < 3) fail("usage: bdd_check_guards.js -- <NAME.wmod> <guards.xls> <out.json> [--algorithm A]");
var wmod = new File(args[0]).getAbsoluteFile(), xls = new File(args[1]).getAbsoluteFile();
var outFile = new File(args[2]).getAbsoluteFile();
var algorithm = "MONOLITHICBDD", deriveFile = null, skipUncontrolled = false;
for (var i = 3; i < args.length; i += 2) {
    if (args[i] == "--no-uncontrolled-reach") { skipUncontrolled = true; i--; continue; }
    if (args[i] == "--algorithm") algorithm = args[i + 1];
    else if (args[i] == "--derive") deriveFile = new File(args[i + 1]);
    else fail("unknown option " + args[i]);
}
if (deriveFile != null && !deriveFile.isFile()) fail("tasks file not found: " + deriveFile);

// rows of the guard file, as written
var lines = Files.readAllLines(xls.toPath(), StandardCharsets.UTF_8);
var header = ("" + lines.get(0)).replace(/^﻿/, "").split("\t");
var iEdge = header.indexOf("Edge <source, event, target>"), iAut = header.indexOf("Automaton"),
    iGuard = header.indexOf("Guard expression");
if (iEdge < 0 || iAut < 0 || iGuard < 0) fail(xls + ": missing columns (found " + header.join(", ") + ")");
var rows = [];
for (var k = 1; k < lines.size(); k++) {
    var line = "" + lines.get(k);
    if (line.trim() == "") continue;
    var c = line.split("\t");
    var guard = c[iGuard].trim();
    if (guard == "" || guard == "TRUE") continue;
    rows.push([c[iEdge].trim(), c[iAut].trim(), guard]);
}

var t0 = System.nanoTime();
var module = new SAXModuleMarshaller(ModuleSubjectFactory.getInstance(), CompilerOperatorTable.getInstance())
    .unmarshal(wmod.toURI());
var options = new EditorSynthesizerOptions();
options.setSynthesisType(SynthesisType.NONBLOCKING_CONTROLLABLE);
options.setSynthesisAlgorithm(SynthesisAlgorithm.valueOf(algorithm));
options.setReachability(true);
var ex = new ExtendedAutomata(module);
var synth = new BDDExtendedSynthesizer(ex, options);
var result = {module: "" + wmod, guards: "" + xls, algorithm: algorithm, synthesis_type: "NONBLOCKING_CONTROLLABLE"};
try {
    synth.synthesize(options);
    var model = new BddLib.Model(ex, synth.getBDDAutomata());
    var SUP = BddLib.field(BDDExtendedSynthesizer, "statesAfterSynthesis").get(synth);
    var REACH = skipUncontrolled ? null : model.reach(model.R, null);
    var CL = model.reach(model.R, SUP);
    result.uncontrolled_reachable_states = skipUncontrolled ? null : model.count(REACH);
    if (skipUncontrolled) {
        result.check4 = "skipped";
        print("Check 4 (uncontrolled > |S_A|): skipped (--no-uncontrolled-reach), the uncontrolled reachable states are not computed.");
    }
    result.closed_loop_states = model.count(CL);
    var x0 = System.nanoTime();
    var controllable = {};
    for each (var decl in module.getEventDeclList()) {
        if ("" + decl.getKind() == "CONTROLLABLE") controllable["" + decl.getName()] = true;
    }
    var OUT = CL.not(), exits = {controllable: [], uncontrollable: []};
    for each (var e in model.events) {
        var into = model.pre(model.R, e, OUT), from = CL.and(into);
        if (!from.isZero()) (controllable[e] ? exits.controllable : exits.uncontrollable).push(e);
        into.free(); from.free();
    }
    OUT.free();
    result.blocking_exit = exits;
    result.blocking_exit_ms = (System.nanoTime() - x0) / 1e6;
    print("Check 4 (arcs from S_A to a state outside S_A): controllable events " + exits.controllable.length +
          ", uncontrollable events " + exits.uncontrollable.length + ".");
    result.guard_check = model.checkGuards(rows, CL);
    if (deriveFile != null) {
        var d0 = System.nanoTime();
        result.derive = model.derive(CL, JSON.parse(new java.lang.String(Files.readAllBytes(deriveFile.toPath()), "UTF-8")));
        result.derive_ms = (System.nanoTime() - d0) / 1e6;
        print("V4 check on the BDDs of S_A: " + result.derive.pairs.length + " pairs (before the ancestor filter).");
    }
    result.jvm_heap_peak_mb = BddLib.heapPeakMb();
} finally {
    synth.done();
}
result.time_ms = (System.nanoTime() - t0) / 1e6;
BddLib.writeJson(outFile, result);
var gc = result.guard_check;
print("Guard check (BDD, " + algorithm + "): " + gc.rows + " rows, closed loop with guards " + gc.closed_loop + ", |S_A| " +
      gc.S_A + ", |CL^S_A| " + gc.xor + ", blocking " + gc.blocking + ", events with different enabling " +
      (gc.events_with_different_enabling.length == 0 ? "none" : gc.events_with_different_enabling.join(" ")) +
      " -> " + (gc.ok ? "PASS" : "FAIL"));
