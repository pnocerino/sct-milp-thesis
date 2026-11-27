/*
 * bdd_lib.js - BDD computations on a Waters module inside Supremica 2.7.1 (Nashorn / jjs, Java 8), loaded by
 * export_guards.js and bdd_explore.js with load().
 *
 * The transition relation is built here from the location domains that BDDExtendedAutomata allocates for every
 * automaton (getSourceLocationDomain / getDestLocationDomain / getLocationIndex), one relation per event:
 *     R_e(x, x') = AND over the automata m with e in their alphabet of OR over the edges q -e-> q' of m of
 *                  (src_m == q & dst_m == q')
 * (automata without e keep their location: the image only renames the domains of the automata of e).
 * It does not depend on the transition relation of the synthesis algorithm (MONOLITHICBDD or PARTITIONBDD), so
 * the closed loop, the coreachable states, the guard check and the V4 check are the same computation for both.
 * Only plain automata are supported (no EFA variables, no guards or actions on the edges of the module):
 * the modules of the constraint framework and the CLI supervisors are of this kind.
 *
 * Counts: number of satisfying assignments over the source location variables (every BDD used here implies
 * valid location codes).
 */

var BddLib = (function () {
    var BDDExtendedAutomata = Java.type("org.supremica.automata.BDD.EFA.BDDExtendedAutomata");
    var ManagementFactory = Java.type("java.lang.management.ManagementFactory");
    var MemoryType = Java.type("java.lang.management.MemoryType");
    var JArray = Java.type("net.sf.javabdd.BDDDomain[]");

    function field(cls, name) {
        var f = cls.class.getDeclaredField(name);
        f.setAccessible(true);
        return f;
    }

    /** Model of the module of exAutomata, on the BDD domains of bddAutomata (getBDDAutomata() of a synthesizer). */
    function Model(exAutomata, bddAutomata) {
        var self = this;
        this.bdd = bddAutomata;
        this.manager = field(BDDExtendedAutomata, "manager").get(bddAutomata);
        this.factory = this.manager.getFactory();
        this.srcVars = bddAutomata.getSourceLocationVarSet();
        var varDomains = field(BDDExtendedAutomata, "sourceVarDomains").get(bddAutomata);
        if (varDomains != null && varDomains.length > 0)
            throw "the module has EFA variables: not supported by bdd_lib.js";
        this.auts = [];              // {name, aut, src, dst, index: locName -> int, alphabet: set}
        this.byName = {};
        for each (var aut in exAutomata.getExtendedAutomataList()) {
            var name = "" + aut.getName();
            var a = {name: name, aut: aut, src: bddAutomata.getSourceLocationDomain(name),
                     dst: bddAutomata.getDestLocationDomain(name), index: {}, alphabet: {}, edges: []};
            for each (var node in aut.getNodes()) a.index["" + node.getName()] = bddAutomata.getLocationIndex(aut, node);
            for each (var ev in aut.getAlphabet()) a.alphabet["" + ev.getName()] = true;
            for each (var edge in aut.getTransitions()) {
                var gab = edge.getGuardActionBlock();
                if (gab != null && (gab.getGuards().size() > 0 || gab.getActions().size() > 0))
                    throw "automaton " + name + ": guards or actions on edges are not supported";
                for each (var id in edge.getLabelBlock().getEventIdentifierList()) {
                    a.edges.push({src: "" + edge.getSource().getName(), event: "" + id.toString(),
                                  dst: "" + edge.getTarget().getName()});
                }
            }
            a.initial = "" + aut.getInitialLocation().getName();
            a.allMarked = aut.isAllMarked();
            a.marked = [];
            for each (var m in aut.getMarkedLocations()) a.marked.push("" + m.getName());
            self.auts.push(a);
            self.byName[name] = a;
        }
        // events: union of the alphabets
        var evs = {};
        for each (var a in this.auts) for (var e in a.alphabet) evs[e] = true;
        this.events = Object.keys(evs).sort();
        this.part = {};              // event -> {auts, srcSet, dstSet, s2d, d2s}
        for each (var e in this.events) {
            var P = this.auts.filter(function (a) { return a.alphabet[e]; });
            var srcArr = new JArray(P.length), dstArr = new JArray(P.length);
            var srcSet = this.factory.emptySet(), dstSet = this.factory.emptySet();
            for (var i = 0; i < P.length; i++) {
                srcArr[i] = P[i].src; dstArr[i] = P[i].dst;
                srcSet = srcSet.union(P[i].src.set()); dstSet = dstSet.union(P[i].dst.set());
            }
            this.part[e] = {auts: P, srcSet: srcSet, dstSet: dstSet,
                            s2d: this.manager.makePairing(srcArr, dstArr), d2s: this.manager.makePairing(dstArr, srcArr)};
        }
        this.one = this.factory.one();
        this.zero = this.factory.zero();
        this.init = this.one.id();
        for each (var a in this.auts) this.init = this.init.and(this.loc(a.name, a.initial));
        this.marked = this.one.id();
        for each (var a in this.auts) {
            if (a.allMarked) continue;
            var mk = this.zero.id();
            for each (var q in a.marked) mk = mk.or(this.loc(a.name, q));
            this.marked = this.marked.and(mk);
        }
        this.R = this.relations(null);
    }

    Model.prototype.loc = function (autName, locName) {
        var a = this.byName[autName];
        if (a == null) throw "unknown automaton " + autName;
        var i = a.index[locName];
        if (i === undefined) throw "unknown location " + locName + " of automaton " + autName;
        return this.manager.createBDD(i, a.src);
    };

    Model.prototype.locDst = function (autName, locName) {
        var a = this.byName[autName];
        return this.manager.createBDD(a.index[locName], a.dst);
    };

    /** R_e for every event; guards (optional): key "aut|src|event|dst" -> BDD over the source state. */
    Model.prototype.relations = function (guards) {
        var R = {};
        for each (var e in this.events) {
            var r = this.one.id();
            for each (var a in this.part[e].auts) {
                var t = this.zero.id();
                for each (var ed in a.edges) {
                    if (ed.event != e) continue;
                    var term = this.manager.createBDD(a.index[ed.src], a.src).and(this.manager.createBDD(a.index[ed.dst], a.dst));
                    if (guards != null) {
                        var g = guards[a.name + "|" + ed.src + "|" + e + "|" + ed.dst];
                        if (g !== undefined) term = term.and(g);
                    }
                    t = t.or(term);
                }
                r = r.and(t);
            }
            R[e] = r;
        }
        return R;
    };

    /** Successors of Z by event e (over source variables). */
    Model.prototype.img = function (R, e, Z) {
        var p = this.part[e];
        return Z.and(R[e]).exist(p.srcSet).replace(p.d2s);
    };

    /** States with an e-transition into Z. */
    Model.prototype.pre = function (R, e, Z) {
        var p = this.part[e];
        return R[e].relprod(Z.replace(p.s2d), p.dstSet);
    };

    /** Reachable states from init staying inside W (W = null: no restriction). */
    Model.prototype.reach = function (R, W) {
        var reached = W == null ? this.init.id() : this.init.and(W);
        var frontier = reached.id();
        while (!frontier.isZero()) {
            var next = this.zero.id();
            for each (var e in this.events) next = next.or(this.img(R, e, frontier));
            if (W != null) next = next.and(W);
            frontier = next.and(reached.not());
            reached = reached.or(frontier);
        }
        return reached;
    };

    /** States of W from which a marked state of W can be reached inside W. */
    Model.prototype.coreach = function (R, W) {
        var reached = this.marked.and(W);
        var frontier = reached.id();
        while (!frontier.isZero()) {
            var prev = this.zero.id();
            for each (var e in this.events) prev = prev.or(this.pre(R, e, frontier));
            prev = prev.and(W);
            frontier = prev.and(reached.not());
            reached = reached.or(frontier);
        }
        return reached;
    };

    Model.prototype.count = function (B) {
        return B.satCount(this.srcVars);
    };

    /** Count of B projected on the automata in names (the others are quantified away). */
    Model.prototype.countProjected = function (B, names) {
        var keep = {}, other = this.factory.emptySet(), kept = this.factory.emptySet();
        for each (var n in names) keep[n] = true;
        for each (var a in this.auts) {
            if (keep[a.name]) kept = kept.union(a.src.set()); else other = other.union(a.src.set());
        }
        return B.exist(other).satCount(kept);
    };

    // ------------------------------------------------------------------ guards (text of the .xls rows)
    var TOKEN = /\s*(==|!=|&|\||!|\(|\)|[A-Za-z0-9_]+)/g;

    /** BDD of a guard expression (grammar of sct_milp.io_guards); atoms Aut_curr == / != Loc. */
    Model.prototype.guardBDD = function (text) {
        var self = this, toks = [], m;
        TOKEN.lastIndex = 0;
        var rest = text.replace(/\s+$/, "");
        while (TOKEN.lastIndex < rest.length) {
            var start = TOKEN.lastIndex;
            m = TOKEN.exec(rest);
            if (m == null || m.index != start) throw "guard " + text + ": unexpected text at " + start;
            toks.push(m[1]);
        }
        var pos = 0;
        function peek() { return toks[pos]; }
        function take(t) { if (toks[pos] != t) throw "guard " + text + ": expected " + t + " at token " + pos; pos++; }
        function orexpr() { var b = andexpr(); while (peek() == "|") { pos++; b = b.or(andexpr()); } return b; }
        function andexpr() { var b = unary(); while (peek() == "&") { pos++; b = b.and(unary()); } return b; }
        function unary() {
            var t = peek();
            if (t == "!") { pos++; return unary().not(); }
            if (t == "(") { pos++; var b = orexpr(); take(")"); return b; }
            if (t == "TRUE" || t == "1") { pos++; return self.one.id(); }
            if (t == "FALSE" || t == "0") { pos++; return self.zero.id(); }
            if (t === undefined || !/_curr$/.test(t)) throw "guard " + text + ": unexpected token " + t;
            pos++;
            var op = peek(); pos++;
            var loc = peek(); pos++;
            var b = self.loc(t.substring(0, t.length - 5), loc);
            if (op == "==") return b;
            if (op == "!=") return b.not();
            throw "guard " + text + ": expected == or != after " + t;
        }
        var b = orexpr();
        if (pos != toks.length) throw "guard " + text + ": unexpected token " + toks[pos];
        return b;
    };

    /** Guard check: closed loop of the module with the guard rows [[edge, automaton, guard], ...] vs SA. */
    Model.prototype.checkGuards = function (rows, SA) {
        var guards = {}, n = 0;
        for each (var row in rows) {
            var mm = /^<\s*([^,<>]+?)\s*,\s*([^,<>]+?)\s*,\s*([^,<>]+?)\s*>$/.exec(row[0]);
            if (mm == null) throw "row " + row[0] + ": not <source, event, target>";
            var g = row[2] == "FALSE" ? this.zero.id() : this.guardBDD(row[2]);
            var key = row[1] + "|" + mm[1] + "|" + mm[2] + "|" + mm[3];
            guards[key] = guards[key] === undefined ? g : guards[key].and(g);
            n++;
        }
        var RG = this.relations(guards);
        var CL = this.reach(RG, null);
        var co = this.coreach(RG, CL);
        var blocking = this.count(CL.and(co.not()));
        var eventsDiff = [];
        for each (var e in this.events) {
            var g = CL.and(this.pre(RG, e, this.one));
            var s = SA.and(this.pre(this.R, e, SA));
            if (!g.equals(s)) eventsDiff.push(e);
        }
        var same = CL.equals(SA);
        return {rows: n, closed_loop: this.count(CL), S_A: this.count(SA), xor: this.count(CL.xor(SA)),
                blocking: blocking, same_states: same, events_with_different_enabling: eventsDiff,
                ok: same && blocking == 0 && eventsDiff.length == 0};
    };

    // ------------------------------------------------------------------ V4 (time precedences from S_A)
    /**
     * tasks: [{task, start, plant, initial, completed}] (single-execution tasks). The argument SB is the closed loop
     * of the supervisor given by the caller: S_A in the pipeline. For every a and b != a, over
     * E_a = S_A & (states with a start_a transition into S_A):
     *   SD: no state of E_a with b not completed  -> start a >= done b
     *   SS: otherwise, no state of E_a with b not started -> start a >= start b
     */
    Model.prototype.derive = function (SB, tasks) {
        var pairs = [], eSizes = {};
        for each (var ta in tasks) {
            var Ea = SB.and(this.pre(this.R, ta.start, SB));
            eSizes[ta.task] = this.count(Ea);
            for each (var tb in tasks) {
                if (tb.task == ta.task) continue;
                var notDone = this.loc(tb.plant, tb.completed).not();
                if (Ea.and(notDone).isZero()) { pairs.push([ta.task, "done", tb.task]); continue; }
                var notStarted = this.loc(tb.plant, tb.initial);
                if (Ea.and(notStarted).isZero()) pairs.push([ta.task, "start", tb.task]);
            }
        }
        return {pairs: pairs, e_sizes: eSizes};
    };

    function heapPeakMb() {
        var total = 0;
        for each (var pool in ManagementFactory.getMemoryPoolMXBeans()) {
            if (pool.getType() == MemoryType.HEAP) total += pool.getPeakUsage().getUsed();
        }
        return total / 1048576;
    }

    function writeJson(file, obj) {
        var w = new java.io.OutputStreamWriter(new java.io.FileOutputStream(file), "UTF-8");
        try { w.write(JSON.stringify(obj, null, 1)); } finally { w.close(); }
    }

    return {Model: Model, heapPeakMb: heapPeakMb, writeJson: writeJson, field: field};
})();
