"""Pure, I/O-free anonymization kernel for conversation sharing (#281 S4).

The single scrub chokepoint for the "share this session" flow. Mirrors the
``_lib_share.py`` / ``_lib_conversation_export.py`` purity contract: no DB, no
filesystem, no env reads, no clock — every input is injected. The whole export
(and every per-card copy) passes through :func:`scrub_text`, so no field can
bypass the redaction, and one mechanism serves both the server exports and the
client-side copies (the TS applier is a dumb executor of :func:`plan_to_wire`).

Three steps, in order (#1274):

1. **Secrets with a key word** (``token: …``, ``DB_PASSWORD=…``,
   ``{"password": "…"}``, ``Authorization: …``, ``Bearer …``) are hidden in the
   original text, also when the plan holds no name. They are searched together,
   so the value of one cannot take the key word of another. A project can be
   called ``token``, and a value can hold a name; once names are replaced, the
   pattern would miss both. This step sees each name as one plain word
   (:func:`_hide_secrets`), so a value does not end at a blank inside the name of
   a folder.

2. **Identity** — a SINGLE pass over the text. All identity tokens
   (observed project roots → ``project-N``, their dash-encoded dirname variants
   → ``-project-N``, home dirs → ``~``, usernames → ``user``, and project labels
   → their root's ``project-N``) compile into ONE alternation regex; each match
   is resolved through a lookup map. A replacement's output is never re-scanned,
   so a project that is called ``project-1`` cannot become ``project-2`` and then
   ``project-3``. A ``[REDACTED:…]`` marker is skipped as a whole: its words can
   be project names too.
   Bounded tokens (labels, usernames) carry explicit shared ASCII guards
   (:data:`_NAME_START` and :data:`_NAME_END`, deliberately NOT ``\\b``): a full
   stop or hyphen behind a name ends it, as at the end of a sentence, unless it
   leads on to a letter or digit, as in ``name.py``. A digit follows the hyphen
   of a generated ``project-N``, which is what protects it from re-matching the
   bare ``project`` label. A lookup miss (impossible by
   construction) yields the fixed sentinel ``ANON_SENTINEL`` — never passthrough.

   **Trie compilation (perf, byte-identical).** The tokens are globally ordered
   longest-text-first, so a flat ``t1|t2|…`` alternation is *longest-match-wins*
   (Python ``re`` takes the first listed alternative that matches, and the first
   that can match at any position is the longest, since two equal-length literals
   cannot both match one position). A flat alternation over ~1300 tokens is
   O(text × alternatives), though — every alternative is retried at every
   position. So :func:`_build_identity_pattern` collapses each MAXIMAL
   CONSECUTIVE RUN of same-boundedness tokens into a trie-structured subgroup
   (shared prefixes fold into nested ``(?:…)`` groups; a node that is both
   end-of-word and has children makes the children group optional-greedy so the
   longest branch wins). An unbounded run is a bare trie; a bounded run — whose
   members share the *same* lookarounds — is one trie wrapped in a single pair of
   guards (the trailing lookahead backtracks through the trie's greedy optionals
   to the longest member that it accepts, exactly as the per-singleton flat form
   would). Bounded runs merge too because real DB
   plans are heavily bounded (~26% project-label tokens), so leaving them
   singleton would keep the identity pass O(text × labels). This is
   byte-identical to the flat alternation *by
   construction*: within a chunk the trie yields the longest matching member;
   across chunks/singletons the first alternative with any match wins, and
   because every token in an earlier chunk is ≥ every later alternative in
   length, "first chunk that matches" is exactly "longest flat alternative that
   matches" (proof + equivalence property test in ``test_conversation_anon``).
   ``plan_to_wire`` and the TS applier are UNTOUCHED (per-card texts are small).

3. **All secrets** — a small documented, high-precision pattern set
   (:data:`SECRET_PATTERNS`). The patterns without a key word wait for this step,
   because ``task-management-dashboard-app`` holds a generic ``sk-…`` key: a name
   that only looks like one has to be replaced as a name first. Each pattern is a
   cross-language descriptor (valid in BOTH Python ``re`` and JS ``RegExp``): no
   inline flags, no named groups, no lookbehind, no ``$n`` templates. The
   effective replacement is ``(group 1 if keep_group_1 else "") + [REDACTED:<name>]``.
   Two patterns are called ``secret-assignment`` (#1276): one for a bare key
   word, and one for a key word with a prefix or a value in quotes, which leaves
   ordinary code such as ``next_token = parse(`` alone.

A second run changes nothing (tested), except where a generated word is itself a
name: a project called ``user`` or ``project-1``, or a folder ``/project``. Also
not covered is a word glued directly to a home directory or to an AWS key,
without any character between.

**Honest guarantee (no over-claiming, #280 privacy):** the tested claim is
"zero *known* identity tokens survive" — observed project roots/labels, home
dirs, usernames, plus the documented secret patterns. NOT comprehensively
detected or guaranteed removed in v1: emails, IPs, hostnames, remote URLs,
session IDs, and any project identity absent from cctally's DB. Best-effort over
known tokens; review before sharing. See ``docs/commands/transcript.md``.
"""
from __future__ import annotations

import dataclasses
import re

ANON_SENTINEL = "(unknown)"
# The guards around a bounded token, shared with the TS applier (deliberately NOT
# `\b`, whose Unicode behavior differs across runtimes).
#
# Before the name: none of these characters. One character, because a Python
# lookbehind needs a fixed width.
_NAME_START = "(?<![A-Za-z0-9_.-])"
# Behind it: no letter, digit or underscore, and no full stop or hyphen that
# leads on to a letter or digit, directly or after underscores. So `name.py`,
# `name-other`, `name_x` and `name.__init__` stay whole, and `name.`, `name...`,
# `name--then` and the `name._` of an emphasized sentence end the name (#1273).
# The marker of a redacted secret counts like the secret it replaced, which began
# with a letter; otherwise a second pass would replace the name before it. Only
# a secret without a key word can stand directly behind a name: the `ma` of
# `ma[REDACTED:generic-sk-key]` was the start of `mask-…` (#1274).
_NAME_END = (r"(?![A-Za-z0-9_]|\[REDACTED:(?:anthropic|generic|github|aws|slack)-"
             r"|[.-]_*(?:[A-Za-z0-9]|\[REDACTED:))")
# What a name may hold that could end a value or look like a separator.
_NOT_PLAIN = re.compile(r"[^A-Za-z0-9._~+/-]")
# An unquoted value can end in the next key word with all that may stand between
# it and its value, such as `_secret_access_key:Optional[str]` (32 characters).
# A prefix before the underscore does not count: no pattern needs it.
_LONGEST_KEY = 40


@dataclasses.dataclass(frozen=True)
class SecretPattern:
    """A cross-language secret descriptor. ``source`` must compile in BOTH
    Python ``re`` and JS ``RegExp`` (no inline flags / named groups / lookbehind).
    ``ignore_case`` is a language-neutral boolean (``re.IGNORECASE`` / JS ``i``);
    ``keep_group_1`` preserves capture group 1 (the key + separator) before the
    ``[REDACTED:<name>]`` marker."""
    name: str
    source: str
    ignore_case: bool
    keep_group_1: bool


@dataclasses.dataclass(frozen=True)
class AnonPlan:
    """An ordered identity token list (``(text, replacement, bounded)``,
    longest-text-first, tie lexical) plus the secret-pattern tuple."""
    tokens: tuple
    patterns: tuple


# The parts of the second `secret-assignment` (#1276).
_KEY = r"(?:api[_-]?key|secret(?:[_-]?(?:access[_-]?)?key)?|token|passwd|password)"
# A value in quotes, such as `b"…"`, or `\"…\"` for JSON inside a string. An
# escaped quote belongs to it, unless no closing quote follows then.
_QUOTED = (r"[bfru]{0,2}(?:\"(?:[^\"\\\r\n]|\\[^\r\n]){6,}\"|\\{0,7}\"[^\"\r\n]{6,}\""
           r"|'(?:[^'\\\r\n]|\\[^\r\n]){6,}'|\\{0,7}'[^'\r\n]{6,}')")
# `str | None = ` or `Dict[str, str] = `, between a key and a value in quotes. It
# is hidden with the value, because a password can look the same:
# `auth_token: abcdefghijk | user = "…"`. The blank before the `=` is needed: a
# key in base64 can end in `=` before a closing quote. Each character fits only
# one part, so that a long run such as `a|a|a|…` is read once.
_TYPE = (r"(?:&'[a-z_]+[ \t]+)?[A-Za-z_&*][A-Za-z0-9_.&*?!]*"
         r"(?:[ \t]*\|[ \t]*[A-Za-z0-9_.&*?!]+)*"
         r"(?:[<\[][A-Za-z0-9_.&*?!<>\[\]]*(?:[ \t]*[|,][ \t]*[A-Za-z0-9_.&*?!<>\[\]]+)*)?"
         r"[ \t]+=[ \t]*")
# A key word behind an underscore, or a bare one, also behind a line break in JSON
# (`\npassword: …`). A call, an index, a list and `$(…)` stay.
_BEHIND_UNDERSCORE = (
    rf"(?:\b|_|\\[nrt]){_KEY}[ \t]*(?::?=(?![=>])|:(?![:=]))[ \t]*"
    r"(?!(?:[A-Za-z_$](?:[A-Za-z0-9_$.?]|::|->)*)?[(\[]|\$\()")
# Any word that ends in a key word, directly before `=`: `PGPASSWORD=…`. This is
# an environment variable, whose password can hold a bracket.
_BEFORE_EQUALS = rf"{_KEY}=(?![=>]|\$\()"
# Any word that ends in a key word, before a value in quotes: `"password": "…"`,
# `["DB_PASSWORD"] = "…"`, `clientSecret: string = "…"`, `'password' => '…'`. Also
# `"Authorization": "Basic …"`, but not before `Bearer`, which has its own pattern.
_BEFORE_QUOTES = (
    rf"(?:{_KEY}|authorization(?=\\{{0,7}}[\"'][^\"'\r\n]{{1,40}}[\"'](?!bearer)))"
    r"(?:\\{0,7}[\"']\]?)?[ \t]*(?::?=(?!=)>?|:(?![:=]))[ \t]*"
    rf"(?=(?:{_TYPE})?{_QUOTED})")
# The value. First a marker, so that the last step does not read the rest of a
# line once per marker.
_VALUE = rf"(?:\[REDACTED:secret-assignment\]|(?:{_TYPE})?{_QUOTED}|[^\s\"']{{6,}})"


# Ordered: authorization-header BEFORE bearer-token (an ``Authorization: Bearer
# …`` line must redact the whole value, not just the token after ``Bearer``);
# anthropic-key BEFORE generic-sk-key (the specific ``sk-ant-…`` name wins).
# The bare ``secret-assignment`` stays beside the second one: one pattern for all
# forms would show values again. In ``"db_password": "abc, secret: "…"`` it ends
# the first value at the quote that opens the second, and goes on behind it. Two
# patterns search the same text, and their hits are joined.
SECRET_PATTERNS = (
    SecretPattern("authorization-header", r"(\bAuthorization:[ \t]*)\S[^\r\n]*", True, True),
    SecretPattern("bearer-token", r"(\bBearer[ \t]+)[A-Za-z0-9._~+/=-]{16,}", True, True),
    SecretPattern("anthropic-key", r"sk-ant-[A-Za-z0-9_-]{8,}", False, False),
    SecretPattern("generic-sk-key", r"sk-[A-Za-z0-9_-]{20,}", False, False),
    SecretPattern("github-token", r"(?:gh[pousr]|github_pat)_[A-Za-z0-9_]{16,}", False, False),
    SecretPattern("aws-access-key", r"AKIA[0-9A-Z]{16}", False, False),
    SecretPattern("slack-token", r"xox[baprs]-[A-Za-z0-9-]{10,}", False, False),
    SecretPattern(
        "secret-assignment",
        r"(\b(?:api[_-]?key|secret|token|passwd|password)\b[ \t]*[=:][ \t]*)"
        r"(?:\[REDACTED:secret-assignment\]"
        r"|\"[^\"\r\n]{6,}\"|'[^'\r\n]{6,}'|[^\s\"']{6,})", True, True),
    SecretPattern(
        "secret-assignment",
        # `(?=[_aspt\\])`, what a match can start with, is only for speed.
        rf"((?=[_aspt\\])(?:{_BEHIND_UNDERSCORE}|{_BEFORE_EQUALS}|{_BEFORE_QUOTES})){_VALUE}",
        True, True),
)


def _dash_encode(path: str) -> str:
    """``/a/b`` -> ``-a-b`` — the Claude project-dir encoding (as it appears in
    ``~/.claude/projects/<encoded>`` and scratchpad paths)."""
    return path.replace("/", "-")


def build_anon_plan(*, project_roots, home_dirs, usernames) -> AnonPlan:
    """Build an :class:`AnonPlan` from injected identity sources.

    ``project_roots`` maps root path -> label, or -> a collection of labels
    (#972 O6: a relabeled Codex root keeps both its repository label and its
    folder name). Numbering is deterministic, lexical by root path
    (``project-1..N``), so CLI and HTTP builds from the same DB produce
    identical plans (byte-parity depends on this). Every label of a root
    targets that root's ``project-N``; a bare label several roots carry maps to
    the LOWEST-numbered of their targets (``setdefault`` over the sorted
    roots), so an added label can move a colliding word to a lower-numbered
    root. String-only inputs build exactly the plan they always built.
    """
    tokens: dict = {}          # (text, bounded) -> replacement
    label_target: dict = {}    # label -> project-N (lowest-N wins)
    for n, root in enumerate(sorted(project_roots), 1):
        if not root:
            continue
        rep = f"project-{n}"
        tokens[(root, False)] = rep
        tokens[(_dash_encode(root), False)] = f"-{rep}"
        labels = project_roots[root]
        if labels is None or isinstance(labels, str):
            labels = (labels,)
        # A None or empty label (alone or inside a collection) names nothing.
        for label in sorted({label for label in labels if label}):
            label_target.setdefault(label, rep)   # lowest-N claims it
    for label, rep in label_target.items():
        tokens[(label, True)] = rep
    for h in home_dirs:
        if h:
            tokens.setdefault((h, False), "~")     # a root already present wins
    for u in usernames:
        if u:
            tokens.setdefault((u, True), "user")
    ordered = tuple(sorted(
        ((t, rep, b) for (t, b), rep in tokens.items()),
        key=lambda x: (-len(x[0]), x[0])))
    return AnonPlan(tokens=ordered, patterns=SECRET_PATTERNS)


# End-of-word sentinel for the trie (no token is the empty string, so "" cannot
# collide with a single-character child key).
_WORD_END = ""


def _trie_to_pattern(node: dict) -> str:
    """Render one trie node to a regex fragment that matches the LONGEST word
    branch reachable from it. Children are keyed by distinct next-characters, so
    the branches of a ``(?:…|…)`` group are mutually exclusive and their order is
    irrelevant. When the node is also end-of-word AND has children, the whole
    descent is wrapped optional-greedy (``(?:…)?``) so the longest branch is tried
    first and a diverging tail backtracks to the shorter complete word. The regex
    therefore only ever matches a COMPLETE inserted word (every accept state is an
    end-of-word node), so ``m.group(0)`` is always a live lookup key."""
    end = _WORD_END in node
    alts = [re.escape(ch) + _trie_to_pattern(node[ch])
            for ch in node if ch != _WORD_END]
    if not alts:
        return ""                       # pure leaf: the word ends here
    if end:
        return "(?:" + "|".join(alts) + ")?"
    if len(alts) == 1:
        return alts[0]
    return "(?:" + "|".join(alts) + ")"


def _build_identity_pattern(tokens: tuple) -> str:
    """Compile the ordered identity tokens to ONE alternation string. Each MAXIMAL
    CONSECUTIVE RUN of same-boundedness tokens collapses into a trie subgroup
    (:func:`_trie_to_pattern`); an unbounded run stays a bare trie, a bounded run
    is wrapped once in ``_NAME_START`` and ``_NAME_END``. Matches
    are byte-identical to a flat longest-first ``t1|t2|…`` alternation of the same
    tokens (unbounded literal, bounded boundary-guarded singleton) — the
    equivalence property test proves it against exactly that flat reference.

    **Bounded runs merge too (byte-identical).** Every bounded token carries the
    *same* guards, so a run's members all start at the match position and share
    one leading ``_NAME_START``; the trailing ``_NAME_END`` sits after the trie,
    and Python backtracks through the trie's greedy optionals to the longest
    member that it accepts — exactly the member a flat alternation of singly
    guarded tokens (longest-first) would pick.
    This matters on real data: an observed DB plan is ~26% bounded project-label
    tokens (336 of 1286), and leaving those as singletons keeps the identity pass
    O(text × labels) — the very blow-up the trie exists to remove."""
    parts: list = []
    run: list = []                      # texts of the current same-boundedness run
    run_bounded = False                 # boundedness of the current run

    def _flush():
        if not run:
            return
        root: dict = {}
        for word in run:
            node = root
            for ch in word:
                node = node.setdefault(ch, {})
            node[_WORD_END] = True
        frag = _trie_to_pattern(root)
        if run_bounded:
            frag = f"{_NAME_START}(?:{frag}){_NAME_END}"
        parts.append(frag)
        run.clear()

    for t, _rep, bounded in tokens:
        if run and bounded != run_bounded:
            _flush()                    # boundary between an unbounded/bounded run
        run_bounded = bounded
        run.append(t)
    _flush()
    return "|".join(parts)


def _hide_secrets(text: str, patterns, names: str = "") -> str:
    """Put its marker in the place of every secret that PATTERNS find.

    They all search one copy of the text that has the same length. So no marker
    takes away a key word that another pattern needs, and a value holds a name
    whole or not at all: in the copy every match of NAMES is one plain word.
    """
    copy = text
    if names:
        copy = re.sub(names, lambda m: _NOT_PLAIN.sub("-", m.group(0)), text)
    found = []
    for sp in patterns:
        # A letter outside ASCII does not protect the key word behind it. The
        # `\b` of JavaScript works like this by itself. Without the case rule,
        # which takes `İ` for an ASCII letter. Only here: a browser cannot read it.
        rx = re.compile(
            sp.source.replace(r"\b", r"(?:\b|(?-i:(?<=[^\x00-\x7F])))"),
            re.IGNORECASE if sp.ignore_case else 0)
        marker, at = f"[REDACTED:{sp.name}]", 0
        while (m := rx.search(copy, at)) is not None:
            start, end = m.end(1) if sp.keep_group_1 else m.start(), m.end()
            if copy.startswith(marker, start):      # hidden already
                at = start + len(marker)
                continue
            found.append((start, end, marker))
            # A value can end in the next key word: `secret: token = …`.
            quoted = copy[end - 1] in "\"'"
            at = max(start, end - _LONGEST_KEY) if sp.keep_group_1 and not quoted else end
    out, done = [], 0
    for start, end, marker in sorted(found, key=lambda f: f[0]):
        if start >= done:
            out += text[done:start], marker
        done = max(done, end)
    return "".join(out) + text[done:]


def scrub_text(text: str, plan: AnonPlan) -> str:
    """Secrets with a key word, then names, then all secrets. Idempotent (tested)."""
    text = _hide_secrets(
        text, [sp for sp in plan.patterns if sp.keep_group_1],
        _build_identity_pattern(
            tuple(t for t in plan.tokens if _NOT_PLAIN.search(t[0]))))
    if plan.tokens:
        lookup = {t: rep for t, rep, _ in plan.tokens}
        markers = "|".join(re.escape(sp.name) for sp in plan.patterns)
        text = re.sub(
            rf"(\[REDACTED:(?:{markers})\])|{_build_identity_pattern(plan.tokens)}",
            lambda m: m.group(1) or lookup.get(m.group(0), ANON_SENTINEL), text)
    for sp in plan.patterns:
        text = _hide_secrets(text, [sp])
    return text


def plan_to_wire(plan: AnonPlan) -> dict:
    """Project an :class:`AnonPlan` to the JSON wire contract the TS applier
    executes: ``{"tokens": [{"text","replacement","bounded"}...],
    "patterns": [{"name","source","ignoreCase","keepGroup1"}...]}``."""
    return {
        "tokens": [{"text": t, "replacement": rep, "bounded": b}
                   for t, rep, b in plan.tokens],
        "patterns": [{"name": sp.name, "source": sp.source,
                      "ignoreCase": sp.ignore_case, "keepGroup1": sp.keep_group_1}
                     for sp in plan.patterns],
    }
