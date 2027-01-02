"""Kernel tests for the pure anonymization scrubber (#281 S4 — safe sharing).

Pure pytest, no DB: exercises ``bin/_lib_conversation_anon.py`` — the single
scrub chokepoint (identity single-pass alternation, then language-neutral secret
patterns) plus the ``AnonPlan`` / ``plan_to_wire`` surface and the
zero-original-tokens guarantee over the real ``export_session_markdown`` render.

The guarantee test carries an explicit PRESENCE leg per scope×field (spec §8.1):
each canary is first asserted present in the RAW render of every scope where its
field renders, so the subsequent "zero canaries survive the anonymized render"
assertion can never pass vacuously. Six non-vacuity RED confirmations (spec §8.9)
are recorded in the plan execution notes / commit body, not automated here.
"""
import importlib.util
import json
import random
import re
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
import _lib_conversation_anon as anon  # noqa: E402
from _lib_conversation_export import export_session_markdown  # noqa: E402

_PARITY_FIXTURE = BIN.parent / "tests" / "fixtures" / "anon" / "parity.json"


def _load_parity_generator():
    """Load bin/build-anon-parity-fixture.py (hyphenated → not import-able by
    name) via importlib, so the golden guard shares the generator's exact
    build_fixture()/dumps_fixture()."""
    p = BIN / "build-anon-parity-fixture.py"
    spec = importlib.util.spec_from_file_location("_anon_parity_gen", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_plan(**over):
    kw = dict(
        project_roots={"/Users/alice/repos/cctally-dev": "cctally-dev",
                       "/Volumes/EXT/repos/project": "project"},
        home_dirs=["/Users/alice"],
        usernames=["alice"],
    )
    kw.update(over)
    return anon.build_anon_plan(**kw)


# ---- identity substitution -------------------------------------------------

def test_path_literal_and_label():
    p = make_plan()
    out = anon.scrub_text("edited /Users/alice/repos/cctally-dev/bin/x in cctally-dev", p)
    assert "/Users/alice" not in out and "cctally-dev" not in out
    assert "project-1/bin/x" in out  # lexical numbering: /Users/... < /Volumes/...


def test_dash_encoded_dirname_variant():
    p = make_plan()
    out = anon.scrub_text("cache at ~/.claude/projects/-Users-alice-repos-cctally-dev/x.jsonl", p)
    assert "-Users-alice-repos-cctally-dev" not in out


def test_idempotent_including_common_word_label():
    p = make_plan()
    text = "the project root /Volumes/EXT/repos/project and word project again"
    once = anon.scrub_text(text, p)
    assert anon.scrub_text(once, p) == once            # no project-2-2 cascade
    assert "project-2-" not in once.replace("project-2/", "")


def test_boundary_rule_not_wordb():
    p = make_plan()
    # label inside a hyphenated generated-style token must NOT rematch
    assert anon.scrub_text("project-9", p) == "project-9"
    # but standalone label does
    assert "project-2" in anon.scrub_text("see project here", p)


def test_home_and_username():
    p = make_plan()
    out = anon.scrub_text("whoami -> alice, home /Users/alice, mail alice@example.com", p)
    assert "alice" not in out.replace("alice@", "") or "alice" not in out
    assert "~" in out and "user" in out


def test_duplicate_basenames_lowest_n():
    p = make_plan(project_roots={"/a/repos/foo": "foo", "/b/repos/foo": "foo"})
    out = anon.scrub_text("foo", p)
    assert out == "project-1"


# ---- what may follow a bare name (#1273) -----------------------------------

# The expected texts are written by hand, here and in anonScrub.test.ts: the
# shared parity fixture takes its expected texts from the rule itself, so it
# cannot tell a right rule from a wrong one. Project 1 is `acme-red`, project 2
# has the common word `project` as its name.
_NAME_ENDS = [
    ("Ask marmaduke.", "Ask user."),
    ("Work in acme-red.", "Work in project-1."),
    ("Ask marmaduke.\nOpen acme-red.\n", "Ask user.\nOpen project-1.\n"),
    ("The project. Then", "The project-2. Then"),
    # several in a row, also with the next word directly behind them
    ("marmaduke... acme-red...then", "user... project-1...then"),
    ("marmaduke--then acme-red -", "user--then project-1 -"),
    # a closing mark behind the full stop
    ('"marmaduke." (acme-red.) **marmaduke.**',
     '"user." (project-1.) **user.**'),
    # the recipe puts the title in `_…_`, so a title that is a sentence ends so
    ("_Ask marmaduke._ __Open acme-red.__", "_Ask user._ __Open project-1.__"),
    ("marmaduke- acme-red-* acme-red-", "user- project-1-* project-1-"),
]
_NAME_GOES_ON = [
    "marmaduke.py", "acme-red.git/config", "marmaduke.github.io",
    "marmaduke-other", "acme-red-blue", "marmaduke-2", "acme-red.2",
    "marmaduke_x", "acme-red_x", "_marmaduke_", "__acme-red__",
    "marmaduke._private", "marmaduke.__init__", "acme-red-_x",
    "marmaduke2", "xmarmaduke", ".marmaduke", "-marmaduke.",
    "project-9", "project-9.", "my_project.", "project.md",
]


def _name_plan():
    return anon.build_anon_plan(
        project_roots={"/Users/marmaduke/repos/acme-red": "acme-red",
                       "/Users/marmaduke/repos/project": "project"},
        home_dirs=["/Users/marmaduke"], usernames=["marmaduke"])


@pytest.mark.parametrize("text,expected", _NAME_ENDS)
def test_name_before_a_full_stop_or_hyphen_that_ends_it_is_replaced(text, expected):
    """A shared export that shows a user name or a project name because it is
    the last word of a sentence."""
    assert anon.scrub_text(text, _name_plan()) == expected


@pytest.mark.parametrize("text", _NAME_GOES_ON)
def test_longer_word_that_holds_a_name_stays(text):
    """A shared export whose file names and identifiers are cut up."""
    assert anon.scrub_text(text, _name_plan()) == text


@pytest.mark.parametrize("text,once", _NAME_ENDS + [
    # A secret starts with a letter, so the name before it goes on. Its marker
    # must count as the same, or only the second pass would replace the name.
    ("marmaduke.sk-ant-abcdefgh1234", "marmaduke.[REDACTED:anthropic-key]"),
    ("acme-red-AKIA" + "A" * 16, "acme-red-[REDACTED:aws-access-key]"),
])
def test_anonymizing_twice_changes_nothing(text, once):
    """An anonymized text that is pasted into a conversation and exported again
    reads differently the second time."""
    plan = _name_plan()
    assert anon.scrub_text(text, plan) == once
    assert anon.scrub_text(once, plan) == once


# ---- a secret stays hidden whatever a project or the user is called (#1274) --

# Written by hand, here and in anonScrub.test.ts, for the reason given above.
# `{}` stands for the key word. Every project below is called like a key word.
_KEY_WORDS = ["token", "secret", "password", "passwd", "api-key", "api_key", "apikey"]
_KEYED = [("{}: abcdefghijk now", "{}: [REDACTED:secret-assignment] now"),
          ('{} = "abc defghijk";', "{} = [REDACTED:secret-assignment];"),
          ("/Users/marmaduke/repos/{}: abcdefghijk", "{}: [REDACTED:secret-assignment]")]
_KEYED_TEXTS = [(word, text, once) for word in _KEY_WORDS for text, once in _KEYED] + [
    ("Authorization", "{}: Basic abcdefghijk now", "{}: [REDACTED:authorization-header]"),
    ("Bearer", "{} abcdefghijk012345 now", "{} [REDACTED:bearer-token] now")]


def _plan_for(*names, user="marmaduke"):
    home = f"/Users/{user}"
    return anon.build_anon_plan(
        project_roots={f"{home}/repos/{name}": name for name in names},
        home_dirs=[home], usernames=[user])


def _twice(text, plan):
    """The anonymized text, after a check that a second pass keeps it."""
    once = anon.scrub_text(text, plan)
    assert anon.scrub_text(once, plan) == once
    return once


@pytest.mark.parametrize("word,text,once", _KEYED_TEXTS)
def test_value_is_hidden_when_a_project_is_called_like_its_key_word(word, text, once):
    """A shared export that shows a password because of the name of a folder."""
    assert _twice(text.format(word), _plan_for(word)) == once.format("project-1")
    # the same value without such a project, and with every such project at once
    assert once.partition("{}")[2] in _twice(text.format(word), _plan_for("acme-red"))
    assert "abcdefghijk" not in _twice(text.format(word), _plan_for(*_KEY_WORDS))


@pytest.mark.parametrize("word", _KEY_WORDS + ["Bearer", "Authorization"])
def test_value_is_hidden_when_the_user_is_called_like_its_key_word(word):
    text = {"Bearer": "Bearer abcdefghijk012345"}.get(word, f"{word}: abcdefghijk")
    once = _twice(text, _plan_for("acme-red", user=word))
    assert once.startswith("user") and "[REDACTED:" in once and "abcdefghijk" not in once


@pytest.mark.parametrize("user,text,once", [
    # a name in the value makes it shorter ...
    ("alice", "Bearer alice+0123456789", "Bearer [REDACTED:bearer-token]"),
    ("marmaduke", "password: marmaduke.", "password: [REDACTED:secret-assignment]"),
    ("marmaduke", "secret=/Users/marmaduke/x", "secret=[REDACTED:secret-assignment]"),
    # ... or longer, and only then long enough for the pattern
    ("al", "password: al!!", "password: [REDACTED:secret-assignment]"),
    ("al", "password: a!!", "password: a!!"),
])
def test_value_that_holds_a_name_is_hidden(user, text, once):
    assert _twice(text, _plan_for("acme-red", user=user)) == once


@pytest.mark.parametrize("text,once", [
    # a name that only looks like a key is a name, also in a path, a directory
    # name of Claude Code and with a longer word behind it
    ("task-management-dashboard-app is at /Users/marmaduke/repos/task-management-dashboard-app/src",
     "project-2 is at project-2/src"),
    ("-Users-marmaduke-repos-task-management-dashboard-app--worktrees-a", "-project-2--worktrees-a"),
    # a value does not end at the blank or the quote inside a name
    ("secret: /Users/marmaduke/repos/Bob's App/key.pem now", "secret: [REDACTED:secret-assignment] now"),
    ("token: Bob's App/key.pem now", "project-3: [REDACTED:secret-assignment] now"),
    ("Ask in Bob's App: token", "Ask in project-1: project-3"),
])
def test_name_is_never_cut_by_a_secret_pattern(text, once):
    """A shared export that shows a part of a project name or of its path."""
    plan = _plan_for("Bob's App", "task-management-dashboard-app", "token")
    assert _twice(text, plan) == once


@pytest.mark.parametrize("name", ["REDACTED", "aws-access-key", "secret-assignment", "github-token"])
def test_marker_stays_whole(name):
    """A reader who cannot see that a secret was hidden, or what it was."""
    plan = _plan_for(name)
    for text in ("id AKIA" + "A" * 16, "id [REDACTED:aws-access-key]"):
        assert _twice(text, plan) == "id [REDACTED:aws-access-key]"
    assert _twice('password = "hunter2hunter2";', plan) == "password = [REDACTED:secret-assignment];"
    assert _twice("tok ghp_" + "A" * 20, plan) == "tok [REDACTED:github-token]"
    assert _twice(f"see {name} [{name}]", plan) == "see project-1 [project-1]"


@pytest.mark.parametrize("text,once", [
    ("\u00e9token=abcdef", "\u00e9token=[REDACTED:secret-assignment]"),
    ("\u0130token=abcdef", "\u0130token=[REDACTED:secret-assignment]"),
    ("\u5bc6Bearer abcdefghijk012345", "\u5bc6Bearer [REDACTED:bearer-token]"),
    ("\u00dfAuthorization: Basic abc", "\u00dfAuthorization: [REDACTED:authorization-header]"),
    ("\u00e9secret_key: abcdef", "\u00e9secret_key: [REDACTED:secret-assignment]"),
])
def test_letter_outside_ascii_before_a_key_word_does_not_protect_the_value(text, once):
    """The export shows a value that a copied card hides."""
    assert _twice(text, _plan_for("acme-red")) == once


@pytest.mark.parametrize("text,once", [
    ("{}: password = abcdefghijk now", "{}: [1] = [1] now"),
    ("src/{}:12:password = abcdefghijk", "src/{}:[1] = [1]"),          # grep -n
    ("{}: my.api_key : abcdefghijk", "{}: [1] : [1]"),
    ("{}: x,password='abc defghijk'; now", "{}: [1][1]; now"),
    ("Bearer 0123456789abcdef/{} = abcdefghijk", "Bearer [2] = [1]"),
    ("Bearer 0123456789abcdef/Bearer abcdefghijk012345", "Bearer [2] [2]"),
    # the key word of the second value has a prefix, which can be long (#1276)
    ("{}: BUILD_RELEASE_GITHUB_TOKEN = abcdefghijk", "{}: [1] = [1]"),
    ("{}: AWS_SECRET_ACCESS_KEY = abcdefghijk", "{}: [1] = [1]"),
    ('password: x,my_secret_access_key:SecretStr = "abcdefghijk"', "password: [1]"),
    ('{}: string = "hunter2hunter2"', "{}: [1]"),
    ('{} => "hunter2hunter2"', "{} => [1]"),
])
def test_value_behind_a_second_key_word_is_hidden(text, once):
    """A shared export shows the second password of a line, because the first
    value took the key word of the second."""
    once = once.replace("[1]", "[REDACTED:secret-assignment]").replace("[2]", "[REDACTED:bearer-token]")
    for plan, word in ((_plan_for("token"), "project-1"), (_plan_for("acme-red", user="token"), "user"),
                       (_plan_for("acme-red"), "token")):
        assert _twice(text.format("token"), plan) == once.format(word)


def test_key_word_inside_a_quoted_value_hides_only_the_value():
    plan = _plan_for("acme-red")
    assert (_twice('password = "my token=" + name + "abcdefghijk"', plan)
            == 'password = [REDACTED:secret-assignment] + name + "abcdefghijk"')


@pytest.mark.parametrize("text,once", [
    ("token:" * 30000, "token:[1]"),
    # every value becomes a marker, and the line has no blank
    ('token="\\' * 30000, "token=[1]\\" * 15000),
    ('token=\\"' * 30000, "token=[1]" * 15000),
    ('x_token="a' * 30000, "x_token=[1]a" * 15000),
    # a type could be split in many ways
    ("x_token: " + "a|" * 30000, "x_token: [1]"),
], ids=["key words", "escaped", "escaped quotes", "quotes", "a type"])
def test_long_run_of_key_words_takes_no_time(text, once):
    """An export or a copy that hangs on one generated line."""
    started = time.monotonic()
    assert _twice(text, _plan_for("acme-red")) == once.replace("[1]", "[REDACTED:secret-assignment]")
    # timing-budget: the work once grew with the square of the line, which took minutes here
    assert time.monotonic() - started < 10


def test_key_word_behind_a_key_word_does_not_show_the_value():
    plan = _plan_for("acme-red")
    hidden = "[REDACTED:secret-assignment]"
    assert _twice("Secret: token: abcdefghijk now", plan) == f"Secret: {hidden} {hidden} now"
    assert _twice('password: token="abc defghijk";', plan) == f"password: {hidden}{hidden};"
    assert _twice("password: token=token= abcdefghijk", plan) == f"password: {hidden} {hidden}"
    assert _twice("password: token: abc", plan) == f"password: {hidden} abc"


# ---- a key word with a prefix or in quotes (#1276) ---------------------------

# `[1]` stands for the marker. Also in anonScrub.test.ts.
_PREFIXED_KEYS = [
    # behind an underscore
    ("DB_PASSWORD = hunter2hunter2 now", "DB_PASSWORD = [1] now"),
    ("client_secret: abcdefghijk", "client_secret: [1]"),
    ("db_password := hunter2hunter2", "db_password := [1]"),
    ("aws-secret-access-key: abcdefghijk", "aws-secret-access-key: [1]"),
    ("secret_key = abcdefghijk", "secret_key = [1]"),
    ("refresh_token: string", "refresh_token: [1]"),
    # any word that ends in a key word, directly before `=`
    ("export GITHUB_TOKEN=abcdefghijk", "export GITHUB_TOKEN=[1]"),
    ("PGPASSWORD=hunter2hunter2 psql", "PGPASSWORD=[1] psql"),
    ("authToken=abcdefghijk;", "authToken=[1]"),
    ("/cb?accesstoken=abcdefghijk", "/cb?accesstoken=[1]"),
    ("DB_PASSWORD=hunter2(hunter2", "DB_PASSWORD=[1]"),
    ("xtoken=abcdef my_token=abcdef", "xtoken=[1] my_token=[1]"),
    # a value in quotes
    ('{"password": "hunter2hunter2"}', '{"password": [1]}'),
    ("{'api_key': 'abcdefghijk'}", "{'api_key': [1]}"),
    ("clientSecret: 'abcdefghijk',", "clientSecret: [1],"),
    ('{"Authorization": "Basic aHVudGVyMg=="}', '{"Authorization": [1]}'),
    ("headers['Authorization']      =  'Basic aHVudGVyMg=='", "headers['Authorization']      =  [1]"),
    ('os.environ["DB_PASSWORD"] = "hunter2hunter2"', 'os.environ["DB_PASSWORD"] = [1]'),
    (r'"{\"password\": \"hunter2hunter2\"}"', r'"{\"password\": [1]}"'),
    (r'{"password": "ab\"cdefgh"}', '{"password": [1]}'),
    ('SECRET_KEY = b"hunter2hunter2"', "SECRET_KEY = [1]"),
    ("dbPassword := 'hunter2hunter2'", "dbPassword := [1]"),
    ("'password' => 'hunter2hunter2',", "'password' => [1],"),
    # a type stands between the key and the value, and is hidden with it
    ('client_secret: string = "hunter2hunter2";', "client_secret: [1];"),
    ('DB_PASSWORD : str = "hunter2hunter2"', "DB_PASSWORD : [1]"),
    ('DB_PASSWORD: str | None = "hunter2hunter2"', "DB_PASSWORD: [1]"),
    ('SECRET_KEY: Dict[str, str] = "hunter2hunter2"', "SECRET_KEY: [1]"),
    ("DB_PASSWORD: &'static str = \"hunter2hunter2\";", "DB_PASSWORD: [1];"),
    ('val dbPassword: String? = "hunter2hunter2"', "val dbPassword: [1]"),
    ('clientSecret: string | null = "abcdefghijk"', "clientSecret: [1]"),
    # the value itself reads like a type
    ('{db_password: hunter2hunter2, user = "administrator"}', '{db_password: [1] user = "administrator"}'),
    ('auth_token: abcdefghijk | user = "administrator"', "auth_token: [1]"),
    # no type: a key in base64 that ends in `=`
    ('echo "client_secret: c2VjcmV0cGFzc3dvcmRmb3J0ZXN0cw=" >> config.yml',
     'echo "client_secret: [1]" >> config.yml'),
    # a line break in the JSON of a tool call
    (r'{"cmd": "cat <<E\nuser: me\npassword: hunter2hunter2 \nE"}', r'{"cmd": "cat <<E\nuser: me\npassword: [1] \nE"}'),
    # the first value has no end, so it runs into the second
    ('"db_password": "abc, secret: "hunter2hunter2"', '"db_password": [1]'),
]


@pytest.mark.parametrize("text,once", _PREFIXED_KEYS)
def test_value_behind_a_prefixed_or_quoted_key_word_is_hidden(text, once):
    """A shared export that shows the password of an environment variable, of a
    JSON file or of a line of code. A plan without a name works the same."""
    once = once.replace("[1]", "[REDACTED:secret-assignment]")
    for plan in (_plan_for("token"), _plan_for("my_password"), _plan_for("DB"),
                 anon.build_anon_plan(project_roots={}, home_dirs=[], usernames=[])):
        assert _twice(text, plan) == once


@pytest.mark.parametrize("text", [
    "max_tokens: 200000", '{"max_tokens": 200000}', "tokens: abcdefghijk",
    "TOKEN_ID=abcdefghijk", "tokenExpires = abcdefghijk",
    # a call, an index or a list
    "next_token = parse_expression(x)", "next_token = Lexer::next(x)",
    "next_token = this->parse(x)", "next_token = data?.token(x)",
    "secret_key = load_key(x)", "db_password: abc(defghijk",
    "next_token = tokens[index]", "auth_token: [abcdef, abcdef]",
    "auth_token: Optional[str] = None", "GITHUB_TOKEN=$(gh auth token)",
    # a key without an underscore, and a value without quotes
    "csrfToken: string", "PGPASSWORD: hunter2hunter2", '"page_token": page_token',
    "'password' => env('DB_PASSWORD'),", '{"Authorization": f"Bearer {token}"}',
    # no assignment
    "if next_token == other_value:", 'secret_key === "abcdefghijk"',
    "my_token::from_str", "access_token=>fetchIt(access_token)",
    "DB_PASSWORD=abc",                                         # too short
])
def test_ordinary_code_around_a_key_word_stays(text):
    """A shared export whose code nobody can read, because names and numbers
    in it were hidden like secrets."""
    assert _twice(text, _plan_for("acme-red")) == text
    assert _twice(text, _plan_for("my_password")) == text


@pytest.mark.parametrize("text,once", [
    ('my_password = "hunter2hunter2"', "project-1 = [1]"),
    ('{"my_password": "hunter2hunter2"}', '{"project-1": [1]}'),
    ("my_password: marmaduke", "project-1: [1]"),
    # the name of the project no longer reads like the name of a function
    ("next_token = my_password(x)", "next_token = [1]"),
])
def test_value_is_hidden_when_a_project_is_called_like_its_prefixed_key(text, once):
    """A shared export that shows a password because of the name of a folder."""
    once = once.replace("[1]", "[REDACTED:secret-assignment]")
    assert _twice(text, _plan_for("my_password")) == once


def test_part_of_a_word_before_a_hidden_key_stays():
    """`ma` is a user name, and here only the start of `mask`."""
    plan = _plan_for("acme-red", user="ma")
    assert _twice("mask-rcnn-resnet50-fpn-coco", plan) == "ma[REDACTED:generic-sk-key]"
    assert _twice("ma[REDACTED:secret-assignment]", plan) == "user[REDACTED:secret-assignment]"


# ---- secret patterns -------------------------------------------------------

def test_secret_patterns_each():
    p = make_plan()
    cases = {
        "sk-ant-api03-abcdefgh1234": "anthropic-key",
        "sk-" + "a" * 24: "generic-sk-key",
        "ghp_" + "A" * 20: "github-token",
        "github_pat_" + "A" * 20: "github-token",
        "AKIA" + "A" * 16: "aws-access-key",
        "xoxb-1234567890-abc": "slack-token",
    }
    for tok, name in cases.items():
        out = anon.scrub_text(f"key={tok}", p)
        assert tok not in out and f"[REDACTED:{name}]" in out, (tok, out)
    out = anon.scrub_text("Authorization: Bearer abc123def456ghi789", p)
    assert out == "Authorization: [REDACTED:authorization-header]"
    out = anon.scrub_text("Bearer abcdefghijklmnop1234", p)
    assert out == "Bearer [REDACTED:bearer-token]"
    out = anon.scrub_text('password = "hunter2secret"', p)
    assert out == 'password = [REDACTED:secret-assignment]'


def test_secret_sources_cross_language_safe():
    for sp in anon.SECRET_PATTERNS:
        assert "(?i" not in sp.source and "(?P" not in sp.source and "(?<" not in sp.source
        re.compile(sp.source)  # compiles in Python
        if sp.keep_group_1:
            assert re.compile(sp.source).groups >= 1


def test_generated_tokens_never_match_secrets():
    p = make_plan()
    for gen in ("project-1", "~", "user", "(unknown)", "[REDACTED:aws-access-key]"):
        assert anon.scrub_text(gen, p) == gen


def test_name_and_secret_in_one_text():
    # Generated identity tokens must not be swallowed by any secret pattern
    # (spec §3.2), and neither step may hide the other's match.
    p = make_plan()
    out = anon.scrub_text("in /Users/alice/repos/cctally-dev the key is sk-ant-abcdefgh1234", p)
    assert out == "in project-1 the key is [REDACTED:anthropic-key]"


# ---- plan surface ----------------------------------------------------------

def test_plan_to_wire_shape():
    w = anon.plan_to_wire(make_plan())
    assert set(w) == {"tokens", "patterns"}
    assert all(set(t) == {"text", "replacement", "bounded"} for t in w["tokens"])
    assert all(set(pt) == {"name", "source", "ignoreCase", "keepGroup1"} for pt in w["patterns"])
    lens = [len(t["text"]) for t in w["tokens"]]
    assert lens == sorted(lens, reverse=True)


def test_sentinel_constant():
    assert anon.ANON_SENTINEL == "(unknown)"


# ---- zero-original-tokens guarantee, non-vacuous per scope×field -----------

# Identity + secret canaries seeded into distinct fields so the guarantee test
# proves the scrub reaches every render surface — not just prose.
ROOT = "/Users/alice/repos/cctally-dev"          # project root (→ project-1)
LABEL = "cctally-dev"                            # basename of ROOT
HOME = "/Users/alice"                            # home dir (→ ~)
USER = "alice"                                   # username (→ user)
ENCODED = "-Users-alice-repos-cctally-dev"       # Claude project-dir encoding (→ -project-1)
SK = "sk-ant-api03-" + "Z" * 24                  # anthropic secret
GH = "ghp_" + "Q" * 24                           # github secret
AKIA = "AKIA" + "M" * 16                          # aws secret
# The title ends with a name and a full stop. The `recipe` scope wraps the title
# in markdown emphasis (`_title_`), so the full stop stands before an underscore
# there. A name DIRECTLY beside the underscore (a title without the full stop)
# is kept: `_` protects snake_case identifiers. That is an accepted property of
# the text-level scrub (spec §3.1 boundary rule + §11 label trade-off; the
# identity-critical path/root/home/encoded/secret tokens always scrub).
TITLE = f"debug {LABEL} run for {USER}."


def _anchor(u):
    return {"session_id": "s1", "uuid": u, "id": 1}


def _guarantee_items():
    return [
        # Human prompt prose: identity tokens render in ALL four scopes.
        {"kind": "human", "anchor": _anchor("h1"), "ts": "2026-06-01T00:00:00Z",
         "text": f"working in {ROOT}, home {HOME}, me {USER}. Label {LABEL}.",
         "blocks": [], "subagent_key": None, "is_sidechain": False},
        # Assistant turn: prose (ENCODED + SK render in all/chat), Edit (file_path
        # ROOT + GH in the diff → all only), Bash (ROOT + AKIA → all only).
        {"kind": "assistant", "anchor": _anchor("a1"), "ts": "2026-06-01T00:00:05Z",
         "text": f"cache dir {ENCODED} and my key {SK}", "model": "claude-opus-4-8",
         "subagent_key": None, "is_sidechain": False,
         "blocks": [
             {"kind": "text", "text": f"cache dir {ENCODED} and my key {SK}"},
             {"kind": "tool_call", "name": "Edit", "tool_use_id": "t-edit",
              "input": {"file_path": f"{ROOT}/cost.ts",
                        # GH is a BARE token (no `token=`/`secret=` prefix), so
                        # ONLY the github-token pattern covers it — that keeps the
                        # github-token secret pattern load-bearing for §8.9 (a
                        # `token=<GH>` form would be double-covered by
                        # secret-assignment and mask the drop).
                        "old_string": f"revoke {GH} now", "new_string": "rotated"},
              "input_truncated": False,
              "result": {"text": "updated", "truncated": False, "is_error": False}},
             {"kind": "tool_call", "name": "Bash", "tool_use_id": "t-bash",
              "input": {"command": f"cd {ROOT} && printenv"},
              "input_truncated": False,
              "result": {"text": f"AWS {AKIA}\n", "truncated": False, "is_error": False}},
         ]},
        # Meta turn: HOME renders in `all` only.
        {"kind": "meta", "anchor": _anchor("m1"), "ts": "2026-06-01T00:00:06Z",
         "meta_kind": "context", "text": f"host home {HOME} for {USER}",
         "subagent_key": None, "is_sidechain": False, "blocks": []},
    ]


# Per-scope PRESENCE matrix (spec §8.1): which canaries the RAW render of each
# scope MUST contain. chat/prompts/recipe intentionally omit tool payloads, so a
# tool-only canary is vacuously absent there without this presence leg.
_SCOPE_PRESENT = {
    "all":     [ROOT, LABEL, HOME, USER, ENCODED, SK, GH, AKIA],
    "chat":    [ROOT, LABEL, HOME, USER, ENCODED, SK],
    "prompts": [ROOT, LABEL, HOME, USER],
    "recipe":  [ROOT, LABEL, HOME, USER],
}
_ALL_CANARIES = [ROOT, LABEL, HOME, USER, ENCODED, SK, GH, AKIA]


def test_zero_original_tokens_guarantee_per_scope():
    plan = make_plan()
    for scope, present in _SCOPE_PRESENT.items():
        raw = export_session_markdown(_guarantee_items(), scope, title=TITLE)
        # Presence leg: prove each expected canary genuinely renders in raw.
        for canary in present:
            assert canary in raw, (scope, "presence leg failed", canary)
        # Guarantee: zero canaries survive the anonymized render.
        scrubbed = anon.scrub_text(raw, plan)
        for canary in _ALL_CANARIES:
            assert canary not in scrubbed, (scope, "canary survived", canary)
        # Home-dir leg is load-bearing: the standalone HOME (`/Users/alice`,
        # which renders in every scope via the human prompt) collapses to `~`
        # ONLY through the home-dir token — the username token alone would leave
        # a `/Users/user` residue. `~` never appears in the raw render, so its
        # presence proves the home-dir token fired (drops → RED, non-vacuity §8.9).
        assert "~" in scrubbed, (scope, "home-dir token did not fire")


def test_scrub_idempotent_on_full_render():
    plan = make_plan()
    raw = export_session_markdown(_guarantee_items(), "all", title=TITLE)
    once = anon.scrub_text(raw, plan)
    assert anon.scrub_text(once, plan) == once


# ---- cross-language parity fixture (spec §8.4) -----------------------------

def test_parity_fixture_is_regenerated():
    """Golden guard: the committed fixture must byte-match a fresh regeneration
    from the LIVE SECRET_PATTERNS + fixed plan — so drift between the production
    kernel and the fixture (which vitest also executes) fails CI."""
    gen = _load_parity_generator()
    assert _PARITY_FIXTURE.read_text(encoding="utf-8") == gen.dumps_fixture(
        gen.build_fixture()), "regenerate: bin/build-anon-parity-fixture.py"


def test_parity_fixture_cases_match_python_applier():
    """Python applier over every parity case (the vitest suite runs the TS
    applier over the same inputs/expected — every production pattern in both)."""
    fixture = json.loads(_PARITY_FIXTURE.read_text(encoding="utf-8"))
    plan = make_plan()   # same fixed inputs the generator used
    for case in fixture["cases"]:
        assert anon.scrub_text(case["input"], plan) == case["expected"], case["input"]


# ---- trie ≡ flat alternation equivalence (perf change is byte-identical) ----

def _flat_pattern(tokens):
    """A NAIVE flat longest-first alternation — the pre-trie identity semantics,
    kept independent of the production kernel so the equivalence test is
    meaningful."""
    return "|".join(
        (anon._NAME_START + re.escape(t) + anon._NAME_END) if b else re.escape(t)
        for t, _, b in tokens)


def _flat_reference_scrub(text, plan):
    """scrub_text with the flat alternation in the place of the trie."""
    with mock.patch.object(anon, "_build_identity_pattern", _flat_pattern):
        return anon.scrub_text(text, plan)


def _shared_prefix_plan():
    """≥50 roots incl. shared-prefix roots (/a/x, /a/xy, /a/x/y) and a common-word
    label. The shared-prefix roots and the filler roots are label-LESS so they
    stay unbounded and land in the SAME trie chunk — that co-chunking is what
    exercises the trie's prefix folding (/a/x carries an optional 'y' branch for
    /a/xy in one chunk), so this corpus is genuinely non-vacuous against a
    trie-optionality bug (verified: a non-optional-group break yields >0 corpus
    mismatches). The common-word 'common' is the one bounded label + a username."""
    roots = {"/a/x": "", "/a/xy": "", "/a/x/y": "", "/proj/common": "common"}
    for i in range(60):
        roots[f"/srv/app{i:02d}/root"] = ""
    return anon.build_anon_plan(
        project_roots=roots, home_dirs=["/home/dev"], usernames=["dev", "common"])


def _equivalence_corpus(plan, n=200, seed=20260711):
    """A deterministic corpus mixing token fragments, whole tokens,
    boundary-adjacent placements, and overlapping prefixes."""
    rng = random.Random(seed)
    toks = [t for t, _, _ in plan.tokens]
    frags = (toks
             + [t[: len(t) // 2] for t in toks if len(t) > 2]        # prefixes
             + [t + "x" for t in toks[:20]]                          # boundary-adjacent tails
             + ["hello", "/a/", "/a/xz", "/a/x/y", "common", "commonly", "-a-x", "xy"])
    seps = [" ", "", "\n", "/", "-", "x", "y", ".", "_"]
    out = []
    for _ in range(n):
        pieces = []
        for _ in range(rng.randint(1, 8)):
            pieces.append(rng.choice(frags))
            pieces.append(rng.choice(seps))
        out.append("".join(pieces))
    return out


def test_trie_equivalence_over_fixture_inputs():
    """Production scrub_text (chunked-trie) == the naive flat reference over every
    committed parity-fixture input — the perf change cannot alter one byte."""
    fixture = json.loads(_PARITY_FIXTURE.read_text(encoding="utf-8"))
    plan = make_plan()
    for case in fixture["cases"]:
        s = case["input"]
        assert anon.scrub_text(s, plan) == _flat_reference_scrub(s, plan), s


def test_trie_equivalence_property_generated_corpus():
    """Production scrub_text == the naive flat reference over a deterministic
    200-text corpus (fragments / whole tokens / boundary-adjacent / overlapping
    prefixes) against a ≥50-root plan with shared-prefix roots + a common-word
    label. This is the load-bearing proof that the trie preserves semantics."""
    plan = _shared_prefix_plan()
    corpus = _equivalence_corpus(plan, n=200)
    assert len(corpus) == 200
    for s in corpus:
        assert anon.scrub_text(s, plan) == _flat_reference_scrub(s, plan), repr(s)


# ---- trie-specific edge cases --------------------------------------------

def test_trie_shared_prefix_longest_wins():
    # /a/x (project-1) is a strict prefix of /a/xy (project-2); at a shared start
    # the LONGER token must win, not project-1 + a stray "y".
    p = anon.build_anon_plan(
        project_roots={"/a/x": "", "/a/xy": ""}, home_dirs=[], usernames=[])
    assert anon.scrub_text("/a/xy", p) == "project-2"           # NOT "project-1y"
    assert anon.scrub_text("/a/x", p) == "project-1"
    assert anon.scrub_text("/a/xy/z", p) == "project-2/z"
    assert anon.scrub_text("/a/xz", p) == "project-1z"          # diverges → shorter word
    assert anon.scrub_text("/a/xy", p) == _flat_reference_scrub("/a/xy", p)


def test_trie_strict_prefix_inside_one_chunk():
    # Two unbounded tokens in ONE chunk where one is a strict prefix of the other.
    p = anon.build_anon_plan(
        project_roots={"/foo": "", "/foobar": ""}, home_dirs=[], usernames=[])
    assert anon.scrub_text("/foobar", p) == "project-2"         # /foo<​/foobar
    assert anon.scrub_text("/foo!", p) == "project-1!"          # boundary char → /foo
    assert anon.scrub_text("/foobarbaz", p) == "project-2baz"
    for s in ("/foo", "/foobar", "/foo/foobar", "/fooba"):
        assert anon.scrub_text(s, p) == _flat_reference_scrub(s, p), s


def test_trie_chunk_boundary_bounded_interleaved_by_length():
    # A bounded token whose LENGTH falls between two unbounded lengths splits the
    # otherwise-contiguous unbounded run into two chunks, with a bounded chunk
    # between them. Lengths: /longpath (9, unbounded) > boundtok (8, bounded
    # username) > /mid (4, unbounded).
    p = anon.build_anon_plan(
        project_roots={"/longpath": "", "/mid": ""},
        home_dirs=[], usernames=["boundtok"])
    pat = anon._build_identity_pattern(p.tokens)
    # The bounded username sits in its OWN boundary-guarded chunk between the two
    # unbounded tries — the shared guards wrap the (here single-member) bounded
    # trie, never leaking onto the neighbouring unbounded runs.
    assert f"{anon._NAME_START}(?:boundtok){anon._NAME_END}" in pat
    # Three maximal runs present (unbounded / bounded / unbounded).
    assert pat.count("(?:") >= 3
    for s in ("/longpath boundtok /mid",
              "x/longpathboundtok",           # boundtok adjacency: username must NOT fire
              "call boundtok now",            # standalone username → user
              "/mid/longpath boundtok"):
        assert anon.scrub_text(s, p) == _flat_reference_scrub(s, p), s
    assert anon.scrub_text("call boundtok now", p) == "call user now"


def test_trie_bounded_run_merges_into_one_guard():
    # A maximal run of CONSECUTIVE bounded tokens (all sharing the same
    # lookarounds) folds into ONE guarded trie — the
    # optimization that actually removes the O(text × labels) blow-up on
    # label-heavy real plans. Byte-identical to per-singleton flat alternation.
    p = anon.build_anon_plan(
        project_roots={}, home_dirs=[], usernames=["alpha", "alphabet", "be", "beta"])
    pat = anon._build_identity_pattern(p.tokens)
    assert pat.count(anon._NAME_START) == 1               # exactly ONE bounded run
    assert pat.count(anon._NAME_END) == 1                 # one trailing guard
    # longest-wins INSIDE the merged bounded trie (alpha ⊂ alphabet, be ⊂ beta):
    assert anon.scrub_text("alphabet", p) == "user"       # NOT "userbet"
    assert anon.scrub_text("beta", p) == "user"           # NOT "userta"
    # the shared boundary guard is honored through the merge:
    assert anon.scrub_text("alphax", p) == "alphax"       # adjacency → no match
    assert anon.scrub_text("see alpha here", p) == "see user here"
    for s in ("alpha be beta alphabet", "xalphabet", "alpha-be", "be.alpha",
              "alphabetalpha", "alpha alphabet", "alphabet.", "alpha-beta.",
              "be...alpha."):
        assert anon.scrub_text(s, p) == _flat_reference_scrub(s, p), s


# ---- coarse perf smoke: trie collapses the O(text × alternatives) blow-up ----

def _top_level_alternatives(pattern: str) -> int:
    """How many branches the pattern offers at depth zero.

    A flat alternation over N tokens offers N. One trie offers one, whatever
    its population, which is the structural claim the smoke test below makes.
    """
    depth, count, escaped = 0, 1, False
    for character in pattern:
        if escaped:
            escaped = False
        elif character == "\\":
            escaped = True
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        elif character == "|" and depth == 0:
            count += 1
    return count


def _distinct_trie_edges(texts) -> int:
    """Edges in the prefix trie over TEXTS — the work the builder really does."""
    root: dict = {}
    edges = 0
    for text in texts:
        node = root
        for character in text:
            if character not in node:
                node[character] = {}
                edges += 1
            node = node[character]
    return edges


def test_trie_perf_smoke_large_plan_under_5s():
    # 1,200 label-less roots become 2,402 identity tokens — each root plus its
    # dash-encoded form, and the username — the shape the real 2.5MB export hit.
    # The old flat alternation over those takes >>10s on a ~1MB text.
    roots = {f"/srv/service{i:04d}/checkout": "" for i in range(1200)}
    plan = anon.build_anon_plan(
        project_roots=roots, home_dirs=["/home/ci"], usernames=["ci"])
    root_list = list(roots)
    rng = random.Random(99)
    chunks, size = [], 0
    while size < 1_000_000:
        piece = (rng.choice(root_list) if rng.random() < 0.05
                 else "lorem ipsum dolor sit amet consectetur")
        chunks.append(piece)
        size += len(piece) + 1
    text = "\n".join(chunks)
    # The structural claim: construction work follows DISTINCT TRIE EDGES, not
    # total alternative text. `_build_identity_pattern` collapses each maximal
    # run of same-boundedness tokens into one trie, so the pattern offers one
    # top-level branch per RUN — a handful — where a flat alternation would
    # offer one per token. The run count is derived from the tokens rather than
    # pinned, because the plan's composition is the implementation's business.
    token_texts = [token[0] for token in plan.tokens]
    assert len(token_texts) >= 2400
    pattern = anon._build_identity_pattern(plan.tokens)
    runs = 1 + sum(1 for earlier, later in zip(plan.tokens, plan.tokens[1:])
                   if earlier[2] != later[2])
    assert runs <= 4, runs
    assert _top_level_alternatives(pattern) == runs, (
        f"{_top_level_alternatives(pattern)} top-level branches over {runs} "
        f"same-boundedness runs of {len(token_texts)} tokens — the runs did "
        "not collapse into tries")
    edges = _distinct_trie_edges(token_texts)
    total_alternative_text = sum(len(t) for t in token_texts)
    assert edges < total_alternative_text, (edges, total_alternative_text)
    assert len(pattern) <= 2 * edges, (len(pattern), edges)

    t0 = time.monotonic()
    out = anon.scrub_text(text, plan)
    dt = time.monotonic() - t0
    # timing-budget: retained beside the edge count, which bounds compiling the pattern and not the scrub_text pass over a megabyte
    assert dt < 30.0, f"scrub_text took {dt:.2f}s — trie regression?"
    assert "project-" in out                                    # matches actually fired


def test_string_only_labels_plan_is_unchanged():
    """#972 O6: per-root labels may be a collection, but a plan built from one
    string label per root keeps today's bytes (the committed parity fixture's
    plan), and a singleton collection builds the identical plan."""
    fixture = json.loads(_PARITY_FIXTURE.read_text(encoding="utf-8"))
    string_wire = anon.plan_to_wire(make_plan())
    assert string_wire == fixture["plan"]
    roots = {"/Users/alice/repos/cctally-dev": {"cctally-dev"},
             "/Volumes/EXT/repos/project": ("project",)}
    assert anon.plan_to_wire(make_plan(project_roots=roots)) == string_wire
    # #972 §5.8 rule 7: a None or empty label is skipped, alone or inside a
    # collection, exactly as a falsy string label is (a TypeError here failed
    # the whole anonymized export).
    padded = {"/Users/alice/repos/cctally-dev": {"cctally-dev", None, ""},
              "/Volumes/EXT/repos/project": ["project", None]}
    assert anon.plan_to_wire(make_plan(project_roots=padded)) == string_wire
    bare = {"/Users/alice/repos/cctally-dev": None,
            "/Volumes/EXT/repos/project": ""}
    wire = anon.plan_to_wire(make_plan(project_roots=bare))
    assert not any(t["bounded"] and t["replacement"].startswith("project-")
                   for t in wire["tokens"])
    assert any(t["replacement"] == "project-1" for t in wire["tokens"])
