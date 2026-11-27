/*
 * export_guards.js - headless export of the Supremica BDD guards (Nashorn / jjs, Java 8 JRE).
 *
 * Replays org.supremica.gui.ide.actions.EditorSynthesizerAction.doAction() (Waters/Supremica 2.7.1)
 * without the GUI: ExtendedAutomata -> BDDExtendedSynthesizer.synthesize -> guard generation, then writes
 * the event/edge/guard table exactly as the GUI "Save the result in a file" option does
 * (header, empty line, "<src, event, dst>\tAutomaton\tGuard\tsize", guard "0" written as FALSE).
 *
 * Guard modes:
 *   --mode per-edge (default)  the guard of every edge is computed on its own with the Supremica primitive
 *                              BDDExtendedGuardGenerator.generateGuard(edge, states), choosing between the
 *                              allowed-states and forbidden-states guard as the ADAPTIVE mode does;
 *                              edges never enabled in a safe state (empty care set) get no row (TRUE).
 *   --mode supremica           the guards of BDDExtendedSynthesizer.generateGuard, as in the GUI.
 *   Why: BDDExtendedGuardGenerator copies the guard computed for one edge to every edge with the same
 *   must-forbidden (or must-allowed) state set, although the guard also depends on the care set of the
 *   edge. Which edge is computed first depends on the iteration order of a HashMap<EdgeProxy, ...> (identity
 *   hash codes), so the result changes from one JVM run/environment to another: e.g. on MERTENS_1 the
 *   guard FALSE of an edge that is never enabled is copied to <S0, start_7, S1> of DynConstr_1, which is
 *   enabled in the supervisor, and the closed loop collapses to 5 states.
 *
 * usage: jjs -cp <Supremica.jar> export_guards.js -- <NAME.wmod> <out_dir> [options]
 *   --mode per-edge|supremica        (default per-edge)
 *   --props <waters.properties>      IDE preferences, as "IDE -p <file>"
 *   --algorithm MONOLITHICBDD|PARTITIONBDD   (default MONOLITHICBDD, first entry of the GUI dialog)
 *   --synth-type NONBLOCKING_CONTROLLABLE|NONBLOCKING   options.setSynthesisType (default NONBLOCKING_CONTROLLABLE:
 *                                    S_A; NONBLOCKING: every event treated as controllable, S_B)
 *   --guards true|false              generate the guards (default true for NONBLOCKING_CONTROLLABLE, false otherwise)
 *   --check-guards true|false        guard check on the BDDs (default true when the guards are generated):
 *                                    closed loop with the guard rows as written = closed loop of S_A (same states,
 *                                    same enabled events in every state), no blocking state
 *   --derive <tasks.json>            V4 check on the BDDs of the supervisor ([{task, start, plant, initial, completed}]
 *                                    of the single-execution tasks): pairs SD (start a >= done b) / SS (start a >= start b)
 *   --supremica-reach true|false     also count the reachable states with Supremica's own getReachableStates() (default false)
 *   --expr ADAPTIVE|ALLOWED|FORBIDDEN       (default ADAPTIVE, GUI default "Adaptive solution")
 *   --reach true|false               remove unreachable states (default true, set by the GUI dialog)
 *   --comp-heuristic / --indp-heuristic true|false   (default false, as the GUI dialog)
 *   --ordering <OrderingAlgorithm>   BDD automata ordering, e.g. AO_HEURISTIC_BFS
 * Counts (bdd_lib.js, the same computation for both algorithms): uncontrolled reachable states, supervisor (the state
 * set returned by the synthesis) & reachable, closed loop = states reachable from the initial state inside the
 * supervisor, blocking states of the closed loop. With PARTITIONBDD the NONBLOCKING branch returns only the coreachable
 * states, so the intersection with the reachable states is always computed here explicitly.
 * output (TAG = "" for NONBLOCKING_CONTROLLABLE, "_SB" for NONBLOCKING):
 *   <out_dir>/<NAME>_cli<TAG>_synthesis_log.txt, <out_dir>/<NAME>_cli<TAG>_bdd.json (counts, checks, V4 pairs, times);
 *   with the guards <out_dir>/<NAME>_cli<TAG>.xls (tab-separated, the format of the GUI "Save the result in a file").
 */

/*
 * export_guards_big.js - export_guards.js for modules too big for it, with the same options and outputs. It differs from
 * export_guards.js in these points (nothing runs before the generation of the guards that did not run there, but the
 * text of the guards is NOT the one of export_guards.js: it depends on the compiled source, work/bdd_exact_notes.md):
 *   --no-uncontrolled-reach   (no value) skips the reachable states of the uncontrolled system, only used to count them;
 *                             uncontrolled_reachable_states and supervisor_and_reachable_states are null, check 4 "skipped"
 *   exact state counts        bdd_exact.js (BigInteger, decimal strings in the JSON; the double of JavaBDD overflows), and
 *                             cheaper reach / coreach; if the count of Supremica (nbrOfStates) is not the exact one of the
 *                             supervisor, the exact one is printed next to it (supervisor_states_exact in the JSON)
 * Use export_guards.js for every instance whose guards are already frozen or recorded with it.
 */

var File = Java.type("java.io.File");
var FileWriter = Java.type("java.io.FileWriter");
var BufferedWriter = Java.type("java.io.BufferedWriter");
var Vector = Java.type("java.util.Vector");
var ArrayList = Java.type("java.util.ArrayList");
var HashMap = Java.type("java.util.HashMap");
var Collections = Java.type("java.util.Collections");
var Comparator = Java.type("java.util.Comparator");
var JDate = Java.type("java.util.Date");
var JString = Java.type("java.lang.String");
var System = Java.type("java.lang.System");

var EventKind = Java.type("net.sourceforge.waters.model.base.EventKind");
var ForeachProxy = Java.type("net.sourceforge.waters.model.module.ForeachProxy");
var ModuleSubjectFactory = Java.type("net.sourceforge.waters.subject.module.ModuleSubjectFactory");
var CompilerOperatorTable = Java.type("net.sourceforge.waters.model.compiler.CompilerOperatorTable");
var SAXModuleMarshaller = Java.type("net.sourceforge.waters.model.marshaller.SAXModuleMarshaller");
var OptionFileManager = Java.type("net.sourceforge.waters.model.options.OptionFileManager");
var Config = Java.type("org.supremica.properties.Config");
var ConfigPages = Java.type("org.supremica.properties.ConfigPages");
var ExtendedAutomata = Java.type("org.supremica.automata.ExtendedAutomata");
var BDDExtendedSynthesizer = Java.type("org.supremica.automata.BDD.EFA.BDDExtendedSynthesizer");
var BDDExtendedGuardGenerator = Java.type("org.supremica.automata.algorithms.Guard.BDDExtendedGuardGenerator");
var EditorSynthesizerOptions = Java.type("org.supremica.automata.algorithms.EditorSynthesizerOptions");
var ExpressionType = Java.type("org.supremica.automata.algorithms.EditorSynthesizerOptions$ExpressionType");
var SynthesisType = Java.type("org.supremica.automata.algorithms.SynthesisType");
var SynthesisAlgorithm = Java.type("org.supremica.automata.algorithms.SynthesisAlgorithm");
var OrderingAlgorithm = Java.type("org.supremica.util.BDD.OrderingAlgorithm");

function fail(msg) {
    System.err.println("ERROR: " + msg);
    exit(2);
}

// ------------------------------------------------------------------ arguments
var args = arguments;
if (args.length < 2) fail("usage: export_guards.js -- <NAME.wmod> <out_dir> [options]");
var wmodFile = new File(args[0]).getAbsoluteFile();
var outDir = new File(args[1]).getAbsoluteFile();
var mode = "per-edge", propsFile = null, algorithm = "MONOLITHICBDD", expr = "ADAPTIVE";
var reach = true, compH = false, indpH = false, ordering = null;
var synthType = "NONBLOCKING_CONTROLLABLE", guardsOpt = null, checkGuardsOpt = null, deriveFile = null;
var supremicaReach = false, skipUncontrolled = false;
for (var i = 2; i < args.length; i += 2) {
    if (args[i] == "--no-uncontrolled-reach") { skipUncontrolled = true; i--; continue; }
    if (i + 1 >= args.length) fail("missing value for " + args[i]);
    var key = args[i], val = args[i + 1];
    if (key == "--mode") mode = val;
    else if (key == "--props") propsFile = new File(val);
    else if (key == "--algorithm") algorithm = val;
    else if (key == "--synth-type") synthType = val;
    else if (key == "--guards") guardsOpt = val == "true";
    else if (key == "--check-guards") checkGuardsOpt = val == "true";
    else if (key == "--derive") deriveFile = new File(val);
    else if (key == "--supremica-reach") supremicaReach = val == "true";
    else if (key == "--expr") expr = val;
    else if (key == "--reach") reach = val == "true";
    else if (key == "--comp-heuristic") compH = val == "true";
    else if (key == "--indp-heuristic") indpH = val == "true";
    else if (key == "--ordering") ordering = val;
    else fail("unknown option " + key);
}
if (mode != "per-edge" && mode != "supremica") fail("--mode must be per-edge or supremica");
if (synthType != "NONBLOCKING_CONTROLLABLE" && synthType != "NONBLOCKING")
    fail("--synth-type must be NONBLOCKING_CONTROLLABLE or NONBLOCKING");
if (algorithm != "MONOLITHICBDD" && algorithm != "PARTITIONBDD") fail("--algorithm must be MONOLITHICBDD or PARTITIONBDD");
var makeGuards = guardsOpt == null ? synthType == "NONBLOCKING_CONTROLLABLE" : guardsOpt;
var checkGuards = makeGuards && (checkGuardsOpt == null ? true : checkGuardsOpt);
if (!wmodFile.isFile()) fail("module not found: " + wmodFile);
if (deriveFile != null && !deriveFile.isFile()) fail("tasks file not found: " + deriveFile);
if (!outDir.isDirectory() && !outDir.mkdirs()) fail("cannot create " + outDir);
var baseName = wmodFile.getName().replaceAll("\\.wmod$", "");
var TAG = synthType == "NONBLOCKING" ? "_SB" : "";
var HERE = new File(__FILE__).getAbsoluteFile().getParentFile();
load(new File(HERE, "bdd_lib.js").getPath());

if (propsFile != null) {
    if (!propsFile.isFile()) fail("properties file not found: " + propsFile);
    OptionFileManager.loadProperties(ConfigPages.ROOT, propsFile);
}
if (ordering != null) Config.BDD_ORDER_ALGO.setValue(OrderingAlgorithm.valueOf(ordering));

// ------------------------------------------------------------------ load the module (editable subject)
var marshaller = new SAXModuleMarshaller(ModuleSubjectFactory.getInstance(), CompilerOperatorTable.getInstance());
var module = marshaller.unmarshal(wmodFile.toURI());
if (module.getComponentList().size() == 0) fail("module is empty");
for each (var sub in module.getComponentList()) {
    if (sub instanceof ForeachProxy) fail("module contains for-each blocks that must be instantiated first");
}

// ------------------------------------------------------------------ options (choices of the GUI dialog)
var options = new EditorSynthesizerOptions();
options.setSynthesisType(SynthesisType.valueOf(synthType));
options.setSynthesisAlgorithm(SynthesisAlgorithm.valueOf(algorithm));
options.setReachability(reach);
options.setCompHeuristic(compH);
options.setIndpHeuristic(indpH);
options.setPrintGuard(true);
options.setSaveInFile(true);
options.setSaveIDDInFile(false);
options.setAddGuards(false);
options.setPeakBDD(false);
options.setOptimization(false);
options.setExpressionType(ExpressionType.valueOf(expr));
options.setEvent("");                   // "Generate guards for ALL controllable events"
options.setOptVariable("");

var eventNames = new Vector();
for each (var decl in module.getEventDeclListModifiable()) {
    if (decl.getKind() == EventKind.CONTROLLABLE) eventNames.add(decl.getName());
}

// ------------------------------------------------------------------ reflection helpers
function field(cls, name) {
    var f = cls.class.getDeclaredField(name);
    f.setAccessible(true);
    return f;
}
var F_EDGE2BDD = field(BDDExtendedGuardGenerator, "edge2BDDMap");
var F_MUST_ALLOWED = field(BDDExtendedGuardGenerator, "edgesMustAllowedStates");
var F_MUST_FORBIDDEN = field(BDDExtendedGuardGenerator, "edgesMustForbiddenStates");
var F_CARE = field(BDDExtendedGuardGenerator, "edgesCareStates");
var F_ALLOWED_FORBIDDEN =field(BDDExtendedGuardGenerator, "allowedForbidden");
var F_NBR_TERMS = field(BDDExtendedGuardGenerator, "nbrOfTerms");
var F_STATES_AFTER = field(BDDExtendedSynthesizer, "statesAfterSynthesis");

/**
 * Guard of one edge, computed on its own (no sharing between edges); returns [guard, nbrOfTerms].
 * An edge with an empty care set (never enabled in a safe state) gets TRUE (no row): its guard is a
 * don't-care, and generateGuard would return FALSE for it (forbidden set = care set = empty).
 */
function edgeGuard(gen, edge) {
    if (F_CARE.get(gen).get(edge).isZero()) return ["1", 1];
    function one(allowed) {
        F_ALLOWED_FORBIDDEN.setBoolean(gen, allowed);
        var states = (allowed ? F_MUST_ALLOWED : F_MUST_FORBIDDEN).get(gen).get(edge);
        var g = gen.generateGuard(edge, states);
        return [g, F_NBR_TERMS.getInt(gen)];
    }
    if (expr == "ALLOWED") return one(true);
    if (expr == "FORBIDDEN") return one(false);
    var a = one(true), f = one(false);           // ADAPTIVE: same choice as the BDDExtendedGuardGenerator constructor
    return f[1] <= a[1] ? f : a;
}

// ------------------------------------------------------------------ synthesis and guard generation
var log = [];
function info(line) { log.push(line); print(line); }

var t0 = System.nanoTime();
var exAutomata = new ExtendedAutomata(module);
var synth = new BDDExtendedSynthesizer(exAutomata, options);
var guardInfoList = new ArrayList();
var guardMs = null;
var result = {module: "" + wmodFile, algorithm: algorithm, synthesis_type: synthType, mode: mode,
              expression: expr, bdd_ordering: "" + Config.BDD_ORDER_ALGO.getValue(), times_ms: {}};
function ms(since) { return (System.nanoTime() - since) / 1e6; }
try {
    info("Options: mode " + mode + ", " + options.getSynthesisType() + ", " + options.getSynthesisAlgorithm() +
         ", expression " + options.getExpressionType() + ", reachability " + options.getReachability() +
         ", complement heuristic " + options.getCompHeuristic() + ", independent heuristic " +
         options.getIndpHeuristic() + ", BDD ordering " + Config.BDD_ORDER_ALGO.getValue());
    info("Algorithm: " + algorithm + ", synthesis type: " + synthType);
    result.bdd_vars = synth.getBDDAutomata().getNumberOfUsedBDDVariables();
    info("Number of used BDD variables: " + result.bdd_vars);
    var s0 = System.nanoTime();
    synth.synthesize(options);
    result.times_ms.synthesis = ms(s0);
    info("Synthesis completed on " + new JDate().toString() + ".");
    info("Synthesis completed after " + synth.getSynthesisTimer().toString() + ".");
    var nbrStates = synth.nbrOfStates();
    result.supremica_supervisor_states = nbrStates;
    info("The " + options.getSynthesisType().toString() + " supervisor consists of " + nbrStates + " states.");

    // ---- guards first, right after the synthesis, as in the original script: the guard text is read from the
    // structure of the BDDs, so no other BDD computation may run before it (it changes the BDD factory, e.g. the
    // variable order after a reordering, and with it the simplified guards)
    if (nbrStates == 0) {
        info("Empty supervisor: no guard is generated.");
        makeGuards = false;
        checkGuards = false;
    }
    if (makeGuards) {
        // event -> (HashMap edge -> guard, HashMap guard -> nbrOfTerms), with the guards "1" (TRUE) left out
        var event2Guards = new HashMap();
        var g0 = System.nanoTime();
        if (mode == "supremica") {
            synth.generateGuard(eventNames, options);
            for each (var e in synth.getEvent2GuardGen().entrySet()) {
                event2Guards.put(e.getKey(), [e.getValue().getEdge2GuardMap(), e.getValue().getGuard2NbrOfTerms()]);
            }
        } else {
            var bddAutomata = synth.getBDDAutomata();
            var safeStates = F_STATES_AFTER.get(synth);
            for each (var ev in eventNames) {
                var gen = new BDDExtendedGuardGenerator(bddAutomata, ev, bddAutomata.getEventName2EdgeBDDMap().get(ev),
                                                        safeStates, options);
                var edge2Guard = new HashMap(), guard2Terms = new HashMap();
                for each (var edge in F_EDGE2BDD.get(gen).keySet()) {
                    var r = edgeGuard(gen, edge);
                    if (r[0] == "1") continue;
                    edge2Guard.put(edge, r[0]);
                    guard2Terms.put(edge, r[1]);       // keyed by edge: the size belongs to the edge's own guard
                }
                if (!edge2Guard.isEmpty()) event2Guards.put(ev, [edge2Guard, guard2Terms]);
            }
        }
        guardMs = (System.nanoTime() - g0) / 1e6;
        info("The guards were generated in " + Math.round(guardMs) + " milliseconds.");

        // ordering and rows exactly as EditorSynthesizerAction
        var edge2ExAutomaton = synth.getBDDAutomata().getEdge2ExAutomatonMap();
        var eventGeoInfo = new HashMap();
        var byAutThenSource = new Comparator(function (o1, o2) {
            var a1 = o1.getValue().getName(), a2 = o2.getValue().getName();
            if (a1.equals(a2)) return o1.getKey().getSource().getName().compareTo(o2.getKey().getSource().getName());
            return a1.compareTo(a2);
        });
        for each (var ev in eventNames) {
            if (!event2Guards.containsKey(ev)) continue;
            var edge2Guard = event2Guards.get(ev)[0];
            var entries = new ArrayList();
            for each (var en in edge2ExAutomaton.entrySet()) {
                if (!edge2Guard.containsKey(en.getKey()) || edge2Guard.get(en.getKey()) == "1") continue;
                entries.add(en);
            }
            Collections.sort(entries, byAutThenSource);
            eventGeoInfo.put(ev, entries);
        }
        for each (var ev in eventGeoInfo.keySet()) {
            var pair = event2Guards.get(ev);
            for each (var en in eventGeoInfo.get(ev)) {
                var guard = pair[0].get(en.getKey());
                var terms = mode == "supremica" ? pair[1].get(guard) : pair[1].get(en.getKey());
                guardInfoList.add([JString.format("<%s, %s, %s>", en.getKey().getSource().getName(), ev,
                                                  en.getKey().getTarget().getName()),
                                   en.getValue().getName(), guard == "0" ? "FALSE" : guard, "" + terms]);
            }
        }
        result.times_ms.guards = guardMs;
        result.guard_rows = guardInfoList.size();

    }

    // ---- explicit intersection with the reachable states, on the relation of bdd_lib.js (both algorithms)
    var c0 = System.nanoTime();
    load(new File(HERE, "bdd_exact.js").getPath());
    var model = new BddLib.Model(exAutomata, synth.getBDDAutomata());
    var SUP = F_STATES_AFTER.get(synth);
    if (SUP == null) SUP = model.zero.id();
    var REACH = skipUncontrolled ? null : model.reach(model.R, null);
    var supReach = skipUncontrolled ? null : SUP.and(REACH);
    var CL = model.reach(model.R, SUP);
    var co = model.coreach(model.R, CL);
    result.times_ms.closed_loop = ms(c0);
    result.uncontrolled_reachable_states = skipUncontrolled ? null : model.count(REACH);
    result.supervisor_and_reachable_states = skipUncontrolled ? null : model.count(supReach);
    result.closed_loop_states = model.count(CL);
    result.closed_loop_blocking_states = model.count(CL.and(co.not()));
    result.events = model.events.length;
    result.automata = model.auts.length;
    if (skipUncontrolled) {
        result.check4 = "skipped";
        info("Uncontrolled reachable states: skipped (--no-uncontrolled-reach).");
        info("Check 4 (blocking exists, uncontrolled > |S_A|): skipped, the uncontrolled reachable states are not computed.");
    } else {
        info("Uncontrolled reachable states: " + result.uncontrolled_reachable_states + ".");
        info("Supervisor (" + synthType + ", " + algorithm + ") intersected with the reachable states: " +
             result.supervisor_and_reachable_states + " states.");
    }
    info("Closed loop (reachable inside the supervisor): " + result.closed_loop_states + " states, " +
         result.closed_loop_blocking_states + " blocking.");
    // the count of Supremica (a double) overflows on big modules: its value is kept, the exact one is printed next to it
    if ("" + nbrStates != result.closed_loop_states && "" + nbrStates != result.supervisor_and_reachable_states) {
        var supExact = model.count(SUP);
        if ("" + nbrStates != supExact) {
            result.supervisor_states_exact = supExact;
            result.supremica_count_overflow = true;
            info("Supremica reports " + nbrStates + " states for the supervisor; exact count (BigInteger): supervisor " +
                 supExact + ", closed loop " + result.closed_loop_states + ".");
        }
    }
    if (supremicaReach) {
        var r0 = System.nanoTime();
        result.supremica_reachable_states = synth.getBDDAutomata().nbrOfStatesBDD(synth.getBDDAutomata().getReachableStates());
        result.times_ms.supremica_reach = ms(r0);
        info("Reachable states counted by Supremica: " + result.supremica_reachable_states + ".");
    }

    // ---- V4: SD / SS pairs on the BDDs of the supervisor
    if (deriveFile != null) {
        var d0 = System.nanoTime();
        var tasks = JSON.parse(new JString(java.nio.file.Files.readAllBytes(deriveFile.toPath()), "UTF-8"));
        result.derive = model.derive(CL, tasks);
        result.times_ms.derive = ms(d0);
        info("V4 check on the BDDs: " + result.derive.pairs.length + " pairs (before the ancestor filter).");
    }
    if (result.closed_loop_states == 0) checkGuards = false;

    // ---- guard check on the BDDs: the rows as they are written to the .xls
    if (checkGuards) {
        var k0 = System.nanoTime();
        var rows = [];
        for each (var row in guardInfoList) rows.push(["" + row[0], "" + row[1], "" + row[2]]);
        result.guard_check = model.checkGuards(rows, CL);
        result.times_ms.guard_check = ms(k0);
        var gc = result.guard_check;
        info("Guard check (BDD): closed loop with guards " + gc.closed_loop + ", |S_A| " + gc.S_A + ", |CL^S_A| " +
             gc.xor + ", blocking " + gc.blocking + ", events with different enabling " +
             (gc.events_with_different_enabling.length == 0 ? "none" : gc.events_with_different_enabling.join(" ")) +
             " -> " + (gc.ok ? "PASS" : "FAIL"));
    }
} finally {
    result.jvm_heap_peak_mb = BddLib.heapPeakMb();
    synth.done();
}
var elapsedMs = (System.nanoTime() - t0) / 1e6;
result.times_ms.total = elapsedMs;

for each (var row in guardInfoList) {
    if (row[2] == "FALSE") info("Edge " + row[0] + " in automaton \"" + row[1] + "\" is FORBIDDEN.");
    else info("Guard " + row[2] + " with the term size " + row[3] + " is generated for edge " + row[0] +
              " of automaton \"" + row[1] + "\".");
}
info("Total time (synthesis + checks + guards, module loading excluded): " + Math.round(elapsedMs) + " ms.");

// ------------------------------------------------------------------ write the files (GUI format)
function writeLines(file, header, lines) {
    var out = new BufferedWriter(new FileWriter(file));
    try {
        if (header != null) { out.write(header); out.newLine(); out.newLine(); }
        for each (var line in lines) { out.write(line); out.newLine(); }
    } finally {
        out.close();
    }
}
if (makeGuards) {
    var xlsFile = new File(outDir, baseName + "_cli" + TAG + ".xls");
    var lines = [];
    for each (var row in guardInfoList) lines.push(row.join("\t"));
    writeLines(xlsFile, "Edge <source, event, target>\tAutomaton\tGuard expression\tGuard size", lines);
    print("Written " + xlsFile + " (" + guardInfoList.size() + " rows)");
}
writeLines(new File(outDir, baseName + "_cli" + TAG + "_synthesis_log.txt"), null, log);
BddLib.writeJson(new File(outDir, baseName + "_cli" + TAG + "_bdd.json"), result);
print("Written " + new File(outDir, baseName + "_cli" + TAG + "_bdd.json"));
