/*
 * bdd_explore.js - reachable states of a module on the BDDs (no synthesis), for the V3 check of NAME_comp.wmod.
 *
 * usage: jjs -cp <Supremica.jar> bdd_explore.js -- <MODULE.wmod> <out.json> [--project <base.wmod>]
 *                                                 [--algorithm MONOLITHICBDD|PARTITIONBDD]
 * The closed loop is the reachable part of the synchronous product of every component of the module (plants,
 * specifications and supervisors alike), computed by bdd_lib.js. Written to out.json: reachable states, blocking
 * states (reachable states from which no marked state can be reached) and, with --project, the number of distinct
 * states of the closed loop projected on the components of base.wmod (the plants and specifications of NAME.wmod).
 */

var File = Java.type("java.io.File");
var System = Java.type("java.lang.System");
var SAXModuleMarshaller = Java.type("net.sourceforge.waters.model.marshaller.SAXModuleMarshaller");
var ModuleSubjectFactory = Java.type("net.sourceforge.waters.subject.module.ModuleSubjectFactory");
var CompilerOperatorTable = Java.type("net.sourceforge.waters.model.compiler.CompilerOperatorTable");
var ExtendedAutomata = Java.type("org.supremica.automata.ExtendedAutomata");
var BDDExtendedSynthesizer = Java.type("org.supremica.automata.BDD.EFA.BDDExtendedSynthesizer");
var EditorSynthesizerOptions = Java.type("org.supremica.automata.algorithms.EditorSynthesizerOptions");
var SynthesisAlgorithm = Java.type("org.supremica.automata.algorithms.SynthesisAlgorithm");

var HERE = new File(__FILE__).getAbsoluteFile().getParentFile();
load(new File(HERE, "bdd_lib.js").getPath());
load(new File(HERE, "bdd_exact.js").getPath());

function fail(msg) { System.err.println("ERROR: " + msg); exit(2); }
var args = arguments;
if (args.length < 2) fail("usage: bdd_explore.js -- <MODULE.wmod> <out.json> [--project <base.wmod>]");
var wmod = new File(args[0]).getAbsoluteFile(), outFile = new File(args[1]).getAbsoluteFile();
var projectFile = null, algorithm = "MONOLITHICBDD";
for (var i = 2; i < args.length; i += 2) {
    if (args[i] == "--project") projectFile = new File(args[i + 1]);
    else if (args[i] == "--algorithm") algorithm = args[i + 1];
    else fail("unknown option " + args[i]);
}
var marshaller = new SAXModuleMarshaller(ModuleSubjectFactory.getInstance(), CompilerOperatorTable.getInstance());
function names(file) {
    var out = [];
    for each (var c in marshaller.unmarshal(file.toURI()).getComponentList()) out.push("" + c.getName());
    return out;
}
var t0 = System.nanoTime();
var module = marshaller.unmarshal(wmod.toURI());
var options = new EditorSynthesizerOptions();
options.setSynthesisAlgorithm(SynthesisAlgorithm.valueOf(algorithm));
var ex = new ExtendedAutomata(module);
var synth = new BDDExtendedSynthesizer(ex, options);
var result = {module: "" + wmod, algorithm: algorithm};
try {
    var model = new BddLib.Model(ex, synth.getBDDAutomata());
    var CL = model.reach(model.R, null);
    var co = model.coreach(model.R, CL);
    result.components = model.auts.map(function (a) { return a.name; });
    result.reachable_states = model.count(CL);
    result.blocking_states = model.count(CL.and(co.not()));
    if (projectFile != null) {
        var base = names(projectFile);
        var missing = base.filter(function (n) { return model.byName[n] === undefined; });
        if (missing.length > 0) fail("components of " + projectFile + " not in the module: " + missing.join(" "));
        result.projected_on = base;
        result.projected_states = model.countProjected(CL, base);
    }
    result.jvm_heap_peak_mb = BddLib.heapPeakMb();
} finally {
    synth.done();
}
result.time_ms = (System.nanoTime() - t0) / 1e6;
BddLib.writeJson(outFile, result);
print("reachable " + result.reachable_states + ", blocking " + result.blocking_states +
      (projectFile != null ? ", projected on " + projectFile.getName() + " " + result.projected_states : ""));
