"""Formatting-proof source matching for the guard tests (test_guards.py, test_notebooks.py).

Everything here reads the AST, never physical lines, so reformatting a file (wrapping, comments, blank lines, quote
style, trailing commas, redundant parentheses) changes no result.

Threat model. These guards catch ACCIDENTAL unguarded writes: a developer adding or moving a delete / grant / PATCH
without its ownership proof, or reaching the REST client some other way than the usual `w.api_client.do("GET", ...)`.
Where the scan can't tell, it fails closed (a reference to api_client / api_client.do it can't prove read-only is a
write). Deliberately obfuscated code is OUT OF SCOPE and not claimed: eval / exec / compile, importlib or __import__,
attribute names built at run time (getattr with a non-literal name, vars() / __dict__ / globals() lookups),
monkey-patching, a client reached through a container or a return value the scan doesn't follow, and code outside
the scanned files. Code review covers those.
Follow-up (not scanned yet): src/lib/inventory.py. The runner hands it whole clients (inventory.AccountInventory(
self.account, ...)); its api_client use is GET-only by construction (inventory.ReadOnly) and covered by its own tests
(test_inventory.py), but the guard scan doesn't read inventory.py itself. Add it to SCANNED with its call sites.
Callee names resolve through the call's lexical scope chain (FunctionIndex._lookup): a name shadowed in an enclosing
function (parameter, assignment, import, a second def), rebound at module level (two bindings, or `global` from a
function) or rebound through `nonlocal` is unresolved, so a write.

  canon(text)        a canonical form of a code fragment: ' and " are the same character; whitespace is dropped,
                     except one space between two identifier / number characters ("if not x" stays, "( a ,b )" is
                     "(a,b)").
  code_text(node)    canon(ast.unparse(node)), with the whitespace inside every string literal collapsed first: a
                     call's or statement's text is the same however its source is wrapped or commented.
  own_text(stmt)     code_text of a simple statement; of a compound statement only its header ("if x:", "elif x:",
                     "for a in b:", "while x:", "with c as d:", "def f(a):", "try:").
  norm_token(token)  a proof token / site fragment in that same form: parsed and unparsed when it is code (a
                     statement, an expression, a header like "if x:" or "if x", a call left open like "f(a, b");
                     text with {placeholders} as ast.unparse renders it inside an f-string; canon() otherwise (SQL
                     text, prose).
  has(text, token)   norm_token(token) is in text.

The proof rule (Source.proof_distance): a proof token is checked BEFORE an operation (a call) when
  (a) the token is in the call itself: its callee and arguments are evaluated before it runs (distance 0); or
  (b) the token is in the header of a compound statement enclosing the call (an if / elif / while test, a for
      iterable, a with item): evaluated before any of its blocks; or
  (c) an EARLIER statement in the same block as the call's statement, or in the same block as one of the statements
      enclosing it, has the token on a path that then completes that statement normally: its own text, or a
      statement inside it (any depth) after which the rest of its block can still fall through (a proof followed by
      an unconditional return / raise / continue / break never reaches the call).
  (a) also covers a change passed into the proof helper itself (`add_acl_entries(..., lambda add: w.permissions...)`:
      an enclosing call in the same statement whose text starts with the token).
  The search stays in the call's function (or the module, for module-level notebook code); a nested function (a
  closure in a function, or a def inside a module-level block such as a loop body) continues in the enclosing scope
  from its def statement; a top-level function or a method ends there.
  Never: a token only in a comment, only after the call, in a sibling branch of the call (the if-body when the call
  is in the else, the try body when the call is in an except handler), or in another function.
  every_path=True is the stricter dominance form, used for reporting: (c) then needs the token on EVERY path that
  completes the earlier statement (an if without else, a for body that may run zero times, or an except handler
  that falls through without the token do not count; a loop counts when every iteration that completes passes it;
  an except handler counts when the try body's first statement already has the token).
Statement distance: the statements of the scope are numbered in source pre-order (every statement, nested ones
included; a nested def or class counts as one statement, its body is a scope of its own). distance = number of the
call's statement - number of the proof statement (the nearest one); 0 = in the call's own statement; through a
closure, the statements between the nested def and the call are added.

Receivers (Source.client_names / do_aliases): the WorkspaceClient / AccountClient objects of a file are found by
assignment and annotation, not only by the name `w`: `x = WorkspaceClient(...)`, `x: WorkspaceClient`, a parameter
annotated with either type, and any plain attribute chain of a known client (no call in the chain), which then stands
for that chain (`acp = self.w.account_access_control_proxy`, `perms = w.permissions`, `client = w.api_client`);
`getattr(x, "name")` reads as `x.name`. `api = w.api_client.do` (or `send = getattr(client, "do")`, `call = api`)
makes a REST call alias. Aliases are flow-insensitive: a name bound to a client anywhere in the file counts as one
everywhere (more sites, never fewer).
The base clients are `w`, the runner's `self.w` / `r.w` and its AccountClient `self.account` / `r.account`; a
function that returns a client call (lab_cli's `account_client()`) makes its result a client.
REST writes (rest_method / method_of): the HTTP method comes from the first positional or the `method=` argument; a
missing or non-literal method counts as a write (fail-closed). Every other reference to a client's api_client or
api_client.do is a write too (unknown_api_uses): any further attribute (`do.__call__`, `api_client.post`), storing
it in a container, `functools.partial`, calling api_client itself, passing it to a callee that can't be resolved
unambiguously (FunctionIndex) or that does anything but GET with it. Allowed: `<api_client>.do(<literal GET>, ...)`
(any other literal method is a REST call site), an alias the scanners follow, and a pass to a resolved callee that
only GETs with it, passes it on to one that does, or keeps it in a field of its own class used only that way
(inventory.ReadOnly).
A statement that can never complete normally (it always returns / raises, e.g. a try whose finally does) carries no
proof to anything after it.
"""
import ast
import copy
import re

CLIENT_TYPES = ("WorkspaceClient", "AccountClient")
MUTATING_HTTP = ("POST", "PUT", "PATCH", "DELETE")
_IDENT = re.compile(r"[A-Za-z0-9_]")
_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)
_EXITS = (ast.Return, ast.Raise, ast.Continue, ast.Break)


def canon(text: str) -> str:
    out, gap = [], False
    for ch in text.replace("'", '"'):
        if ch.isspace():
            gap = True
            continue
        if gap and out and _IDENT.match(out[-1]) and _IDENT.match(ch):
            out.append(" ")
        gap = False
        out.append(ch)
    return "".join(out)


class _Collapse(ast.NodeTransformer):
    def visit_Constant(self, node):
        if isinstance(node.value, str):
            return ast.copy_location(ast.Constant(re.sub(r"\s+", " ", node.value)), node)
        return node


def _unparse(node) -> str:
    return ast.unparse(_Collapse().visit(copy.deepcopy(node)))


def code_text(node) -> str:
    return canon(_unparse(node))


def literal(node):
    """The text of a str constant or f-string ({} for each placeholder), else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    return None


def _closers(text: str) -> str:
    """The brackets that close what text leaves open (string literals skipped)."""
    stack, quote, i = [], None, 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 1
            elif text.startswith(quote, i):
                i += len(quote) - 1
                quote = None
        elif ch in "'\"":
            quote = ch * 3 if text.startswith(ch * 3, i) else ch
            i += len(quote) - 1
        elif ch in "([{":
            stack.append({"(": ")", "[": "]", "{": "}"}[ch])
        elif ch in ")]}" and stack:
            stack.pop()
        i += 1
    return "".join(reversed(stack))


_TOKENS = {}


def norm_token(token: str) -> str:
    if token in _TOKENS:
        return _TOKENS[token]
    t = token.strip()
    el = t.startswith("elif ")
    body = "if " + t[5:] if el else t
    close = _closers(body)
    tries = [("stmt", body + close, close)]
    if body.endswith(":"):
        tries.append(("header", body + " pass", ""))
    elif not close:
        tries.append(("header-no-colon", body + ": pass", ""))
    out = None
    for kind, code, closed in tries:
        try:
            src = Source(code)
        except SyntaxError:
            continue
        if len(src.tree.body) != 1:
            continue
        st = src.tree.body[0]
        if kind == "stmt":
            text = code_text(st.value if isinstance(st, ast.Expr) else st)
            if closed:
                if not text.endswith(canon(closed)):
                    continue
                text = text[:len(text) - len(canon(closed))]
        else:
            if not blocks(st):
                continue
            text = src.own_text(st)
            if kind == "header-no-colon":
                text = text[:-1]
        out = "el" + text if el else text
        break
    if out is None and "{" in t and "'''" not in t and not t.endswith("'"):
        try:                                       # SQL / text with placeholders: as ast.unparse renders an f-string
            expr = ast.parse("f'''" + t + "'''", mode="eval").body
            text = code_text(expr)
            out = text[2:-1] if text.startswith('f"') and text.endswith('"') else None
        except SyntaxError:
            pass
    _TOKENS[token] = canon(t) if out is None else out
    return _TOKENS[token]


def has(text: str, token: str) -> bool:
    return norm_token(token) in text


def blocks(st) -> list:
    """The statement lists of a compound statement (if: body, orelse; try: body, handlers, orelse, finalbody)."""
    if isinstance(st, (ast.If, ast.For, ast.AsyncFor, ast.While)):
        return [st.body, st.orelse]
    if isinstance(st, (ast.With, ast.AsyncWith)):
        return [st.body]
    if isinstance(st, ast.Try) or type(st).__name__ == "TryStar":
        return [st.body, *[h.body for h in st.handlers], st.orelse, st.finalbody]
    if type(st).__name__ == "Match":
        return [c.body for c in st.cases]
    return []


def _completes(st) -> bool:
    """False only if st can never complete normally (it always returns / raises / continues / breaks)."""
    if isinstance(st, _EXITS):
        return False
    if isinstance(st, ast.If):
        return falls_through(st.body) or falls_through(st.orelse)
    if isinstance(st, (ast.With, ast.AsyncWith)):
        return falls_through(st.body)
    if isinstance(st, ast.Try):
        if st.finalbody and not falls_through(st.finalbody):
            return False
        return falls_through(st.body + st.orelse) or any(falls_through(h.body) for h in st.handlers)
    return True


def falls_through(stmts) -> bool:
    return all(_completes(s) for s in stmts)


class Source:
    """One parsed file: parents, statements, scopes, own texts (cached)."""

    def __init__(self, text: str, name: str = "<src>"):
        self.text, self.name = text, name
        self.tree = ast.parse(text)
        self.parent = {}
        for node in ast.walk(self.tree):
            for ch in ast.iter_child_nodes(node):
                self.parent[ch] = node
        self._own, self._order = {}, {}

    @classmethod
    def file(cls, path: str):
        with open(path) as f:
            return cls(f.read(), path)

    # ---------------------------------------------------------------- structure
    def stmt_of(self, node):
        """The innermost statement containing node (node itself if it is one)."""
        while not isinstance(node, ast.stmt):
            node = self.parent[node]
        return node

    def parent_stmt(self, st):
        """(enclosing statement or scope node, the statement list holding st)."""
        p = self.parent[st]
        if isinstance(p, ast.ExceptHandler) or type(p).__name__ == "match_case":
            return self.parent[p], p.body
        lists = [p.body] if isinstance(p, _SCOPES) else blocks(p)
        return p, next(lst for lst in lists if any(x is st for x in lst))

    def scope_of(self, node):
        """The innermost function / class / module holding node's statement."""
        p = self.parent_stmt(self.stmt_of(node))[0]
        while not isinstance(p, _SCOPES):
            p = self.parent_stmt(p)[0]
        return p

    def functions(self, name: str) -> list:
        return [n for n in ast.walk(self.tree) if isinstance(n, _FUNCS) and n.name == name]

    def function(self, name: str):
        """The one function called `name` in the file (any depth)."""
        found = self.functions(name)
        assert len(found) == 1, f"{self.name}: {len(found)} functions named {name}"
        return found[0]

    def order(self, scope) -> dict:
        """{id(statement): number} in source pre-order within scope (nested defs / classes: one statement)."""
        if id(scope) not in self._order:
            num = {}

            def walk(stmts):
                for s in stmts:
                    num[id(s)] = len(num)
                    if not isinstance(s, _SCOPES):
                        for b in blocks(s):
                            walk(b)
            walk(scope.body)
            self._order[id(scope)] = num
        return self._order[id(scope)]

    def own_text(self, st) -> str:
        if id(st) not in self._own:
            self._own[id(st)] = self._header(st)
        return self._own[id(st)]

    def _header(self, st) -> str:
        if isinstance(st, ast.If):
            p = self.parent.get(st)
            el = isinstance(p, ast.If) and len(p.orelse) == 1 and p.orelse[0] is st
            return canon(("elif " if el else "if ") + _unparse(st.test) + ":")
        if isinstance(st, ast.While):
            return canon("while " + _unparse(st.test) + ":")
        if isinstance(st, (ast.For, ast.AsyncFor)):
            return canon(f"for {_unparse(st.target)} in {_unparse(st.iter)}:")
        if isinstance(st, (ast.With, ast.AsyncWith)):
            return canon("with " + ", ".join(_unparse(i) for i in st.items) + ":")
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            head = copy.copy(st)
            head.body = [ast.Pass()]
            return canon(_unparse(head).rsplit("\n", 1)[0])
        if isinstance(st, ast.Try) or type(st).__name__ == "TryStar":
            return "try:"
        if type(st).__name__ == "Match":
            return canon("match " + _unparse(st.subject) + ":")
        return code_text(st)

    # ---------------------------------------------------------------- the proof rule
    def _through(self, st, tok, every):
        """Proof statements in st after which execution can still complete st normally (every=True: such a proof on
        EVERY path that completes st); None if there is none."""
        if not _completes(st):                     # always returns / raises / ...: nothing after it runs
            return None
        if tok in self.own_text(st):
            return [st]
        if isinstance(st, _SCOPES):
            return None
        if not every:
            hits = [h for b in blocks(st) for h in (self._block_through(b, tok, False) or [])]
            return hits or None
        if isinstance(st, ast.If):
            paths = [st.body, st.orelse]
        elif isinstance(st, ast.Try):
            if st.finalbody:
                fin = self._block_through(st.finalbody, tok, True)
                if fin:
                    return fin
            first = self._through(st.body[0], tok, True)
            paths = [st.body + st.orelse] + ([] if first else [h.body for h in st.handlers])
        elif isinstance(st, (ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)):
            paths = [st.body]                      # a loop: every iteration that completes
        else:
            return None
        hits = []
        for p in paths:
            got = self._block_through(p, tok, True)
            if got:
                hits += got
            elif falls_through(p):
                return None
        return hits or None

    def _block_through(self, stmts, tok, every):
        hits = None
        for i, s in enumerate(stmts):
            got = self._through(s, tok, every)
            if got and every:
                return got
            if got and falls_through(stmts[i + 1:]):
                hits = got                         # the latest that still reaches the end of the block
            if not _completes(s):
                break
        return hits

    def proof_distance(self, call, token, every_path=False):
        """Statement distance of the nearest proof of `token` checked before `call` (the rule in the module
        docstring), None if there is none."""
        tok = norm_token(token)
        if tok in code_text(call):
            return 0
        node = self.parent[call]
        while not isinstance(node, ast.stmt):              # (a) the change is passed into the proof helper's call
            if isinstance(node, ast.Call) and code_text(node).startswith(tok):
                return 0
            node = self.parent[node]
        anchor, extra = self.stmt_of(call), 0
        while True:
            scope = self.scope_of(anchor)
            num = self.order(scope)
            here, best, x = num[id(anchor)], None, anchor
            while x is not scope:
                parent, siblings = self.parent_stmt(x)
                i = next(k for k, s in enumerate(siblings) if s is x)
                for s in reversed(siblings[:i]):
                    got = self._through(s, tok, every_path)
                    if got:
                        d = here - (min if every_path else max)(num[id(g)] for g in got)
                        best = d if best is None else min(best, d)
                        break
                if parent is not scope and tok in self.own_text(parent):
                    d = here - num[id(parent)]
                    best = d if best is None else min(best, d)
                x = parent
            if best is not None:
                return extra + best
            if not isinstance(scope, _FUNCS):
                return None
            holder = self.parent_stmt(scope)[0]
            outer = holder
            while not isinstance(outer, _SCOPES):
                outer = self.parent_stmt(outer)[0]
            if holder is outer and not isinstance(outer, _FUNCS):
                return None                        # a top-level function or a method: its scope ends here
            extra += here + 1                      # a closure: on in the enclosing scope, from the nested def
            anchor = scope

    # ---------------------------------------------------------------- receivers
    BASE_CLIENTS = ("w", "self.w", "r.w", "self.r.w", "self.account", "r.account", "self.r.account")

    def client_names(self, base=BASE_CLIENTS) -> set:
        """Expressions (as unparsed) that hold a WorkspaceClient / AccountClient or a part of one in this file
        (flow-insensitive)."""
        return set(self.client_map(base))

    def client_map(self, base=BASE_CLIENTS) -> dict:
        """{expression: what it stands for}: a client itself maps to itself, an alias to the chain it was assigned
        (`perms = w.permissions`: {"perms": "w.permissions"})."""
        known = {b: b for b in base}
        factories = self.client_factories()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.arg) and node.annotation is not None and _is_client_type(node.annotation):
                known[node.arg] = node.arg
        changed = True
        while changed:
            changed = False
            for node in ast.walk(self.tree):
                pairs = []
                if isinstance(node, ast.Assign):
                    pairs = [(t, node.value) for t in node.targets]
                elif isinstance(node, ast.AnnAssign):
                    pairs = [(node.target, None if _is_client_type(node.annotation) else node.value)]
                    if node.value is None and not _is_client_type(node.annotation):
                        pairs = []
                for t, v in pairs:
                    if isinstance(t, (ast.Name, ast.Attribute)) and (v is None or self.is_client(v, known, factories)):
                        name = ast.unparse(t)
                        if name not in known:
                            chain = v is not None and chain_text(v) is not None
                            known[name] = resolve(chain_text(v), known) if chain else name
                            changed = True
        return known

    def client_factories(self) -> set:
        """Functions of this file that return a WorkspaceClient / AccountClient (any return of a client call)."""
        out = set()
        for fn in ast.walk(self.tree):
            if isinstance(fn, _FUNCS) and any(
                    isinstance(r, ast.Return) and r.value is not None and any(
                        isinstance(c, ast.Call) and _callee_name(c) in CLIENT_TYPES for c in ast.walk(r.value))
                    for r in ast.walk(fn)):
                out.add(fn.name)
        return out

    @staticmethod
    def is_client(v, known, factories=()) -> bool:
        if isinstance(v, ast.Call) and chain_text(v) is None:
            return _callee_name(v) in CLIENT_TYPES or _callee_name(v) in factories
        text = chain_text(v)                       # a plain attribute chain (getattr with a literal name included)
        return text is not None and is_client_recv(resolve(text, known), known) and \
            not resolve(text, known).endswith(".do")

    def do_aliases(self, cmap) -> set:
        """Names (or attribute chains) bound to a client's api_client.do, directly or through another alias
        (`api = w.api_client.do`, `call = api`, `do = getattr(client, "do")` with `client = w.api_client`)."""
        out, changed = set(), True
        while changed:
            changed = False
            for node in ast.walk(self.tree):
                if isinstance(node, ast.Assign) and is_do(node.value, cmap, out):
                    for t in node.targets:
                        name = chain_text(t)
                        if name and name not in out:
                            out.add(name)
                            changed = True
        return out

def _is_client_type(annotation) -> bool:
    text = ast.unparse(annotation).strip("'\"")
    return any(re.search(rf"(^|[.\s|\[]){t}($|[\s|\]])", text) for t in CLIENT_TYPES)


def resolve(recv: str, cmap: dict) -> str:
    """recv with a leading alias replaced by what it stands for (`perms.set` -> `w.permissions.set`)."""
    for k in sorted(cmap, key=len, reverse=True):
        if (recv == k or recv.startswith(k + ".")) and cmap[k] != k:
            return resolve(cmap[k] + recv[len(k):], cmap)
    return recv


def _callee_name(call) -> str:
    f = call.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""


def is_client_recv(recv: str, clients) -> bool:
    return any(recv == c or recv.startswith(c + ".") for c in clients)


def chain_text(node):
    """`a.b.c` for a plain attribute chain, `getattr(a, "b")` read as `a.b`; None for anything else."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = chain_text(node.value)
        return None if base is None else f"{base}.{node.attr}"
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr" and \
            len(node.args) == 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
        base = chain_text(node.args[0])
        return None if base is None else f"{base}.{node.args[1].value}"
    return None


def is_do(node, cmap, aliases=()) -> bool:
    """node stands for a client's api_client.do (directly, by alias, or through getattr)."""
    text = chain_text(node)
    if text is None:
        return False
    if text in aliases:
        return True
    r = resolve(text, cmap)
    return r.endswith(".api_client.do") and is_client_recv(r, cmap)


def is_api_client(node, cmap) -> bool:
    text = chain_text(node)
    if text is None:
        return False
    r = resolve(text, cmap)
    return r.endswith(".api_client") and is_client_recv(r, cmap)


def method_of(call) -> str:
    """The upper-cased HTTP method of a REST call, from its first positional or its `method=` argument; "?" when it is
    missing or not a string literal (a variable or an expression): then it counts as a write (fail-closed)."""
    node = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "method"), None)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.upper()
    return "?"


def is_write_method(method) -> bool:
    return method == "?" or method in MUTATING_HTTP


def rest_method(call, aliases=("api", "do"), cmap=None, any_do=False):
    """method_of(call) if call is a REST call, else None. A REST call: a client's api_client.do, by any alias or getattr
    (cmap / aliases), a name in `aliases`, and, with any_do, any `<x>.do(...)` / `<x>.api(...)` (the runner's own)."""
    f = call.func
    if isinstance(f, ast.Name) and f.id in aliases:
        return method_of(call)
    if cmap is not None and is_do(f, cmap, aliases):
        return method_of(call)
    text = chain_text(f)
    if any_do and text and "." in text and text.rsplit(".", 1)[1] in ("api", "do"):
        return method_of(call)
    if cmap is None and isinstance(f, ast.Attribute) and f.attr in ("api", "do"):
        return method_of(call)
    return None


class FunctionIndex:
    """The functions, classes and methods of a set of files, to decide what a callee does with a REST callable (or
    an api_client) it is handed: read_only_arg. A callee is resolved only when that is unambiguous; anything else
    counts as a write.

    Resolution of `call(...)`: a name defined once at the top level of the calling file, else imported into it
    (`from m import f`, `import m as x` then `x.f`) and defined once at the top level of that module; a class there
    is its constructor (`__init__`, `self` skipped). `x.m(...)`: `self.m` / `cls.m` in a method of a class, `C().m`
    and `C.m` for a class C resolved as above, the method defined once in the class's own body (no inheritance):
    `self` / `cls` skipped for a bound call and a classmethod, nothing skipped for a staticmethod or `C.m(...)` of a
    plain method. Every other callee (an unknown object's method, `functools.partial`, a builtin, a lambda) is
    unresolved."""

    def __init__(self, sources):
        self.sources = list(sources)
        self.modules = {}
        for s in self.sources:
            self.modules.setdefault(_module_name(s.name), s)
        self.where = {}                           # id(def) -> Source
        for s in self.sources:
            for n in ast.walk(s.tree):
                if isinstance(n, (*_FUNCS, ast.ClassDef)):
                    self.where[id(n)] = s

    # ------------------------------------------------------------------ lexical name resolution
    @staticmethod
    def _bindings(scope, name):
        """(bindings of `name` made in `scope` itself, declared global, declared nonlocal). A binding is
        ("def", node) for a def / class of that name, ("import", node, alias), or ("other", node) for a parameter, an
        assignment target (incl. for / with / except / walrus / comprehension variables, conservatively), a del.
        Nested function / class / lambda bodies are scopes of their own and not looked into."""
        out, glob, nonloc = [], False, False
        if isinstance(scope, (*_FUNCS, ast.Lambda)):
            a = scope.args
            for p in a.posonlyargs + a.args + a.kwonlyargs + [x for x in (a.vararg, a.kwarg) if x]:
                if p.arg == name:
                    out.append(("other", p))

        def walk(node):
            for ch in ast.iter_child_nodes(node):
                if isinstance(ch, (*_FUNCS, ast.ClassDef)):
                    if ch.name == name:
                        out.append(("def", ch))
                    continue
                if isinstance(ch, ast.Lambda):
                    continue
                if isinstance(ch, ast.Name) and ch.id == name and isinstance(ch.ctx, (ast.Store, ast.Del)):
                    out.append(("other", ch))
                elif isinstance(ch, ast.ExceptHandler) and ch.name == name:
                    out.append(("other", ch))
                elif isinstance(ch, (ast.Import, ast.ImportFrom)):
                    for al in ch.names:
                        if (al.asname or al.name.split(".")[0]) == name:
                            out.append(("import", ch, al))
                elif isinstance(ch, ast.Global) and name in ch.names:
                    nonlocal glob
                    glob = True
                elif isinstance(ch, ast.Nonlocal) and name in ch.names:
                    nonlocal nonloc
                    nonloc = True
                elif type(ch).__name__ in ("MatchAs", "MatchStar") and getattr(ch, "name", None) == name:
                    out.append(("other", ch))
                walk(ch)
        for st in scope.body if isinstance(scope, (*_FUNCS, ast.Module, ast.ClassDef)) else [scope.body]:
            walk(ast.Module(body=[st], type_ignores=[])) if isinstance(st, ast.stmt) else walk(st)
            if isinstance(st, (*_FUNCS, ast.ClassDef)) and st.name == name and not any(b[1] is st for b in out):
                out.append(("def", st))
        return out, glob, nonloc

    def _module_binding(self, src, name):
        """The one module-level binding of `name` in src: also counting `global name` rebindings inside functions.
        None if there are none or more than one."""
        found, _, _ = self._bindings(src.tree, name)
        for fn in ast.walk(src.tree):
            if isinstance(fn, _FUNCS):
                b, glob, _ = self._bindings(fn, name)
                if glob:
                    found += b
        return found[0] if len(found) == 1 else None

    def _lookup(self, src, name, at, depth=0):
        """What `name` stands for at node `at`, by Python's scope chain (enclosing functions, then the module):
        ("def", def / class node, its Source) or ("module", Source); None (unresolved, a write) when the name is
        bound in an enclosing function to anything but exactly one def / class, bound more than once (or by
        `global` from a function) at module level, not bound at all (a builtin, an unknown), or imported from a
        module outside the index."""
        scopes, p = [], src.parent.get(at)
        while p is not None:
            if isinstance(p, (*_FUNCS, ast.Lambda)):
                scopes.append(p)
            p = src.parent.get(p)
        for sc in scopes:
            b, glob, nonloc = self._bindings(sc, name)
            if glob:
                break
            if nonloc and b:
                return None                        # rebinds an enclosing function's name: not a single def
            if nonloc or not b:
                continue
            if len(b) == 1 and b[0][0] == "def":
                return "def", b[0][1], src
            return None
        b = self._module_binding(src, name)
        if b is None or depth > 3:
            return None
        if b[0] == "def":
            return "def", b[1], src
        if b[0] == "import":
            node, al = b[1], b[2]
            if isinstance(node, ast.Import):
                mod = self.modules.get(al.name) if (al.asname or "." not in al.name) else None
                return ("module", mod) if mod is not None else None
            if node.module and not node.level and node.module in self.modules:
                other = self.modules[node.module]
                return self._lookup(other, al.name, other.tree, depth + 1)
        return None

    def _def_named(self, src, expr):
        """The def / class an expression names at its place (`f`, `C`, or `module.f` / `module.C`), with its Source."""
        if isinstance(expr, ast.Name):
            got = self._lookup(src, expr.id, expr)
        elif isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
            mod = self._lookup(src, expr.value.id, expr)
            got = self._lookup(mod[1], expr.attr, mod[1].tree) if mod and mod[0] == "module" else None
        else:
            got = None
        return (got[1], got[2]) if got and got[0] == "def" else (None, None)

    def _class_of(self, src, expr):
        d, s = self._def_named(src, expr)
        return (d, s) if isinstance(d, ast.ClassDef) else (None, None)

    @staticmethod
    def _method(cls, name):
        found = [n for n in cls.body if isinstance(n, _FUNCS) and n.name == name]
        return found[0] if len(found) == 1 else None

    @staticmethod
    def _kind(fn) -> str:
        names = {ast.unparse(d) for d in fn.decorator_list}
        if fn.decorator_list and not names <= {"staticmethod", "classmethod"}:
            return "decorated"                     # another decorator: unknown signature
        return "static" if "staticmethod" in names else "class" if "classmethod" in names else "plain"

    def resolve(self, src, call):
        """(function, its Source, parameters skipped, its class or None) of the callee of `call`, or None."""
        f = call.func
        d, s = self._def_named(src, f) if isinstance(f, (ast.Name, ast.Attribute)) else (None, None)
        if isinstance(d, _FUNCS):
            return (d, s, 0, None) if self._kind(d) == "plain" else None
        if isinstance(d, ast.ClassDef):
            init = self._method(d, "__init__")
            return (init, s, 1, d) if init is not None and self._kind(init) == "plain" else None
        if not isinstance(f, ast.Attribute):
            return None
        recv, bound = f.value, True
        if isinstance(recv, ast.Name) and recv.id in ("self", "cls"):
            cls, s = self._self_class(src, call, recv.id), src
        elif isinstance(recv, ast.Call) and not recv.args and not recv.keywords:
            cls, s = self._class_of(src, recv.func)
        else:
            cls, s = self._class_of(src, recv)
            bound = False
        if cls is None:
            return None
        m = self._method(cls, f.attr)
        if m is None:
            return None
        kind = self._kind(m)
        if kind == "decorated":
            return None
        skip = 0 if kind == "static" else 1 if (kind == "class" or bound) else 0
        return m, s, skip, cls

    def _self_class(self, src, node, name):
        """The class of `self` / `cls` at node: the method directly in a class whose first parameter it is, never
        rebound in it; else None."""
        fn = src.parent.get(node)
        while fn is not None and not isinstance(fn, (*_FUNCS, ast.Lambda)):
            fn = src.parent.get(fn)
        cls = src.parent.get(fn) if fn is not None else None
        if not isinstance(fn, _FUNCS) or not isinstance(cls, ast.ClassDef):
            return None
        first = (fn.args.posonlyargs + fn.args.args)[:1]
        b, _, _ = self._bindings(fn, name)
        return cls if first and first[0].arg == name and len(b) == 1 else None

    @staticmethod
    def _enclosing_class(src, node):
        p = src.parent.get(node)
        while p is not None and not isinstance(p, ast.ClassDef):
            p = src.parent.get(p)
        return p

    def read_only_arg(self, src, call, pos=None, kw=None, as_do=True, depth=0) -> bool:
        """True only if the callee of `call` resolves (see the class docstring) and takes the argument (position pos /
        keyword kw), and does nothing with it but call it with a literal non-mutating method (as_do: it is
        api_client.do) or call .do on it the same way (as_do=False: it is the api_client), pass it on to a callee for
        which the same holds, or store it in a field of its own class that is used only that way."""
        got = self.resolve(src, call) if depth <= 4 else None
        if got is None:
            return False
        fn, fsrc, skip, cls = got
        a = fn.args
        names = [x.arg for x in a.posonlyargs + a.args][skip:]
        if pos is not None:
            if pos >= len(names):
                return False
            param = names[pos]
        elif kw in [x.arg for x in a.args][skip:] + [x.arg for x in a.kwonlyargs]:
            param = kw
        else:
            return False
        return self._param_read_only(fsrc, fn, param, depth, as_do, cls)

    def _used_read_only(self, src, n, as_do, depth) -> bool:
        """n (a reference to the callable / client) is only called with a literal non-mutating method, or passed to a
        read-only callee."""
        p = src.parent[n]
        if as_do and isinstance(p, ast.Call) and p.func is n:
            return not is_write_method(method_of(p))
        if not as_do and isinstance(p, ast.Attribute) and p.attr == "do" and \
                isinstance(src.parent.get(p), ast.Call) and src.parent[p].func is p:
            return not is_write_method(method_of(src.parent[p]))
        if isinstance(p, ast.Call) and any(x is n for x in p.args):
            return self.read_only_arg(src, p, next(i for i, x in enumerate(p.args) if x is n), None, as_do, depth + 1)
        if isinstance(p, ast.keyword) and p.arg and isinstance(src.parent.get(p), ast.Call):
            return self.read_only_arg(src, src.parent[p], None, p.arg, as_do, depth + 1)
        return False

    def _param_read_only(self, src, fn, param, depth, as_do, cls) -> bool:
        fields = set()
        for n in ast.walk(fn):
            if not (isinstance(n, ast.Name) and n.id == param):
                continue
            if not isinstance(n.ctx, ast.Load):
                return False                       # rebound: unknown
            field = self._stored_field(src, n) if cls is not None else None
            if field:
                fields.add(field)
            elif not self._used_read_only(src, n, as_do, depth):
                return False
        for field in fields:                        # self.<field> = param: every use of self.<field> in the class
            for n in ast.walk(cls):
                if isinstance(n, ast.Attribute) and n.attr == field and isinstance(n.value, ast.Name) and \
                        n.value.id == "self" and isinstance(n.ctx, ast.Load):
                    if not self._used_read_only(src, n, as_do, depth):
                        return False
        return True

    @staticmethod
    def _stored_field(src, n):
        """`self.<field> = n` (also pairwise in `self.a, self.b = n, x`): the field's name, else None."""
        p = src.parent[n]
        targets, value = None, None
        if isinstance(p, ast.Assign) and p.value is n:
            targets = p.targets
        elif isinstance(p, ast.Tuple) and isinstance(src.parent.get(p), ast.Assign) and src.parent[p].value is p:
            i = next(k for k, x in enumerate(p.elts) if x is n)
            targets = [t.elts[i] for t in src.parent[p].targets
                       if isinstance(t, ast.Tuple) and len(t.elts) == len(p.elts)]
            value = i
        if not targets or (value is not None and len(targets) != len(src.parent[p].targets)):
            return None
        names = {t.attr for t in targets if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and
                 t.value.id == "self"}
        return next(iter(names)) if len(names) == 1 and len(targets) == 1 else None


def _module_name(path: str) -> str:
    import os
    return os.path.splitext(os.path.basename(path))[0]


def unknown_api_uses(src, cmap, aliases, index) -> list:
    """[(node, what)] of every reference to a client's api_client or api_client.do (or an alias of either) that is not
    one of: a direct REST call `<it>.do(...)` / `<do>(...)` (judged by its method), `getattr(<api_client>, "do")`
    (judged as that), an alias the scanners follow (`x = <it>`), or an argument of a callee that provably only GETs
    with it (FunctionIndex.read_only_arg). Everything else counts as a write (fail-closed): any further attribute of
    api_client.do (`.__call__`, `.__get__`, ...), any other attribute or getattr of api_client, storing it in a
    container, `functools.partial`, an unresolved callee."""
    out = []
    for n in ast.walk(src.tree):
        do = is_do(n, cmap, aliases)
        client = not do and is_api_client(n, cmap)
        if not (do or client) or isinstance(getattr(n, "ctx", None), (ast.Store, ast.Del)):
            continue
        p = src.parent.get(n)
        if client and isinstance(p, ast.Attribute) and p.attr == "do":
            continue                               # <api_client>.do: judged as a do reference
        if client and isinstance(p, ast.Call) and _getattr_of(p, n) == "do":
            continue                               # getattr(<api_client>, "do"): judged as a do reference
        if do and isinstance(p, ast.Call) and p.func is n:
            continue                               # a REST call: judged by its method (a write unless a literal GET)
        if isinstance(p, ast.Assign) and p.value is n and all(chain_text(t) for t in p.targets):
            continue                               # an alias: followed (client_map / do_aliases)
        if isinstance(p, ast.Call) and any(x is n for x in p.args):
            ok = index.read_only_arg(src, p, next(i for i, x in enumerate(p.args) if x is n), None, do)
        elif isinstance(p, ast.keyword) and p.arg and isinstance(src.parent.get(p), ast.Call):
            ok = index.read_only_arg(src, src.parent[p], None, p.arg, do)
        else:
            ok = False
        if not ok:
            what = "api_client.do" if do else "api_client"
            how = (f".{p.attr}" if isinstance(p, ast.Attribute) else
                   f"getattr {_getattr_of(p, n)!r}" if isinstance(p, ast.Call) and _getattr_of(p, n) else
                   "called" if isinstance(p, ast.Call) and p.func is n else
                   "passed to " + (chain_text((src.parent[p] if isinstance(p, ast.keyword) else p).func) or "a callee")
                   if isinstance(p, (ast.Call, ast.keyword)) else f"used in {type(p).__name__}")
            out.append((n, f"{what} {how}"))
    return out


def _getattr_of(call, n):
    """The literal attribute name of `getattr(n, "<name>")`, None for any other call."""
    if isinstance(call.func, ast.Name) and call.func.id == "getattr" and call.args and call.args[0] is n:
        return call.args[1].value if len(call.args) > 1 and isinstance(call.args[1], ast.Constant) else "?"
    return None
