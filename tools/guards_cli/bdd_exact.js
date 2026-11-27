/*
 * bdd_exact.js - exact state counts and cheaper BDD operations for bdd_lib.js. Loaded AFTER bdd_lib.js by
 * bdd_check_guards.js, bdd_explore.js and export_guards_big.js; NOT by export_guards.js and not edited into bdd_lib.js:
 * any change to the source that export_guards.js compiles before the guards (even code that runs after them) changes
 * the text of the guards (work/bdd_exact_notes.md).
 *
 * Overrides of BddLib.Model.prototype (the results are the same sets and numbers, only cheaper / exact):
 *   count, countProjected   exact count (BigInteger) as a decimal string. BDD.satCount(varset) of JavaBDD counts in a
 *                           double over ALL the variables of the factory (about 3 x the source variables): beyond 2^1024
 *                           it overflows and returns 1 (or 0, or garbage), e.g. a module with 89 tasks (1250 variables).
 *                           Here: iterative post-order walk of the nodes (explicit stack), memo on the node index; a
 *                           node of rank i (position of its variable among the counted variables, in the variable
 *                           order) counts the assignments of the variables of rank >= i, and the ranks skipped between
 *                           a node and its child are free (a factor 2 each).
 *   img, pre                relprod (and + exist in one operation) and free() of the temporary BDDs
 *   reach, coreach          free() of the intermediate BDDs of the loops (the BDDs the caller passes are never freed)
 */

(function () {
    var BigInteger = Java.type("java.math.BigInteger");
    var JHashMap = Java.type("java.util.HashMap");
    var Model = BddLib.Model;

    /** Exact number (decimal string) of the assignments of the variables vars (int[]) that satisfy B. */
    function exactCount(factory, B, vars) {
        var n = vars.length, order = [], rank = [], i;
        for (i = 0; i < n; i++) order.push(vars[i]);
        order.sort(function (a, b) { return factory.var2Level(a) - factory.var2Level(b); });
        for (i = 0; i < n; i++) rank[order[i]] = i;
        function rk(u) {
            var r = rank[u.var()];
            if (r === undefined) throw "exact count: the BDD depends on the variable " + u.var() + ", not counted";
            return r;
        }
        if (B.isZero()) return "0";
        if (B.isOne()) return BigInteger.ONE.shiftLeft(n).toString();
        var memo = new JHashMap();                 // node index -> BigInteger
        var stack = [B.id()];
        while (stack.length > 0) {
            var u = stack[stack.length - 1], id = u.hashCode();
            if (memo.containsKey(id)) { stack.pop(); u.free(); continue; }
            var kids = [u.low(), u.high()], todo = [];
            for each (var k in kids) {
                if (!k.isZero() && !k.isOne() && !memo.containsKey(k.hashCode())) todo.push(k); else k.free();
            }
            if (todo.length > 0) { for each (var t in todo) stack.push(t); continue; }
            var i0 = rk(u), total = BigInteger.ZERO;
            for each (var c in [u.low(), u.high()]) {
                if (c.isOne()) total = total.add(BigInteger.ONE.shiftLeft(n - i0 - 1));
                else if (!c.isZero()) total = total.add(memo.get(c.hashCode()).shiftLeft(rk(c) - i0 - 1));
                c.free();
            }
            memo.put(id, total);
            stack.pop(); u.free();
        }
        return memo.get(B.hashCode()).shiftLeft(rk(B)).toString();
    }

    Model.prototype.count = function (B) {
        return exactCount(this.factory, B, this.srcVars.toArray());
    };

    Model.prototype.countProjected = function (B, names) {
        var keep = {}, other = this.factory.emptySet(), kept = [];
        for each (var n in names) keep[n] = true;
        for each (var a in this.auts) {
            if (keep[a.name]) { for each (var v in a.src.vars()) kept.push(v); } else other = other.union(a.src.set());
        }
        var P = B.exist(other);
        var c = exactCount(this.factory, P, Java.to(kept, "int[]"));
        P.free();
        return c;
    };

    Model.prototype.img = function (R, e, Z) {
        var p = this.part[e];
        var x = R[e].relprod(Z, p.srcSet);           // exists src. (R_e & Z); Z belongs to the caller
        var y = x.replace(p.d2s);
        x.free();
        return y;
    };

    Model.prototype.pre = function (R, e, Z) {
        var p = this.part[e];
        var zr = Z.replace(p.s2d);
        var r = R[e].relprod(zr, p.dstSet);
        zr.free();
        return r;
    };

    Model.prototype.reach = function (R, W) {
        var reached = W == null ? this.init.id() : this.init.and(W);
        var frontier = reached.id();
        while (!frontier.isZero()) {
            var next = this.zero.id();
            for each (var e in this.events) {
                var im = this.img(R, e, frontier), u = next.or(im);
                im.free(); next.free(); next = u;
            }
            if (W != null) { var w = next.and(W); next.free(); next = w; }
            var nr = reached.not(), nf = next.and(nr);
            nr.free(); next.free(); frontier.free(); frontier = nf;
            var r2 = reached.or(frontier);
            reached.free(); reached = r2;
        }
        frontier.free();
        return reached;
    };

    Model.prototype.coreach = function (R, W) {
        var reached = this.marked.and(W);
        var frontier = reached.id();
        while (!frontier.isZero()) {
            var prev = this.zero.id();
            for each (var e in this.events) {
                var pr = this.pre(R, e, frontier), u = prev.or(pr);
                pr.free(); prev.free(); prev = u;
            }
            var pw = prev.and(W); prev.free(); prev = pw;
            var nr = reached.not(), nf = prev.and(nr);
            nr.free(); prev.free(); frontier.free(); frontier = nf;
            var r2 = reached.or(frontier);
            reached.free(); reached = r2;
        }
        frontier.free();
        return reached;
    };

    BddLib.exactCount = exactCount;
})();
