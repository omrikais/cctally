#!/usr/bin/env python3
"""Generate the cross-language anon parity fixture (#281 S4, spec §8.4).

``tests/fixtures/anon/parity.json`` is GENERATED from the production
``SECRET_PATTERNS`` + a FIXED fixture identity plan (the same inputs as
``tests/test_conversation_anon.make_plan``), so pytest, vitest, and this
generator all agree on one plan. The file carries::

    {"plan": {…plan_to_wire output…},
     "cases": [{"input": "…", "expected": "…scrub_text output…"}, …],
     "keyWordNames": {"plan": …, "cases": …}}

The second group has projects that are called like the key word of a secret, like
a word of a marker or like a key (#1274).

pytest runs the Python applier and vitest runs the TS applier over the SAME
inputs/expected — so every PRODUCTION secret pattern executes in both runtimes,
and a Python/JS drift is a test failure, not a silent leak. A pytest golden
guard (``test_conversation_anon.test_parity_fixture_is_regenerated``) regenerates
this file in-process and byte-compares, so fixture↔production drift fails CI.

Usage: ``bin/build-anon-parity-fixture.py`` — writes the JSON, prints the path.
"""
import json
import pathlib
import sys

BIN = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
import _lib_conversation_anon as anon  # noqa: E402

FIXTURE_PATH = (BIN.parent / "tests" / "fixtures" / "anon" / "parity.json")

# The FIXED fixture identity plan — MUST match test_conversation_anon.make_plan
# so the three consumers (generator, pytest, vitest) share one plan.
_PROJECT_ROOTS = {
    "/Users/alice/repos/cctally-dev": "cctally-dev",
    "/Volumes/EXT/repos/project": "project",
}
_HOME_DIRS = ["/Users/alice"]
_USERNAMES = ["alice"]

# One text per form of a prefixed or quoted key word (#1276), for both groups.
_PREFIXED_KEY_INPUTS = [
    "DB_PASSWORD = hunter2hunter2 client_secret: abcdefghijk secret_key := abcdefghijk",
    "PGPASSWORD=hunter2hunter2 authToken=abcdefghijk /cb?accesstoken=abcdefghijk",
    '{"password": "hunter2hunter2", \'api_key\': \'abcdefghijk\'}',
    'os.environ["DB_PASSWORD"] = "hunter2hunter2"; clientSecret: \'abcdefghijk\'',
    r'"{\"password\": \"hunter2hunter2\"}" {"password": "ab\"cdefgh"}',
    "SECRET_KEY = b\"hunter2hunter2\"; 'password' => 'hunter2hunter2'",
    'DB_PASSWORD: str | None = "hunter2hunter2"\nclient_secret: string = "hunter2hunter2";',
    "const DB_PASSWORD: &'static str = \"hunter2hunter2\"; val dbPassword: String? = \"hunter2hunter2\"",
    '{db_password: hunter2hunter2, user = "administrator"} auth_token: abcdefghijk | user = "administrator"',
    r'{"cmd": "cat <<E\npassword: hunter2hunter2 \nE"}',          # JSON of a tool call
    '{"Authorization": "Basic aHVudGVyMg=="} {"Authorization": f"Bearer {token}"}',
    'echo "client_secret: c2VjcmV0cGFzc3dvcmRmb3J0ZXN0cw=" >> config.yml',
    '"db_password": "abc, secret: "hunter2hunter2"',             # no closing quote
    "token: BUILD_RELEASE_GITHUB_TOKEN = abcdefghijk",
    "token: AWS_SECRET_ACCESS_KEY = abcdefghijk",
    'password: x,my_secret_access_key:SecretStr = "abcdefghijk"',
    "\u00e9secret_key: abcdefghijk",                             # a letter outside ASCII
    # ordinary code
    "max_tokens: 200000 next_token = parse(x) next_token = Lexer::next(x)",
    'csrfToken: string "page_token": page_token GITHUB_TOKEN=$(gh auth token)',
    "if next_token == other_value: access_token=>fetchIt(x)",
]

# Representative inputs: one per identity token class + one per production secret
# pattern + an idempotence case + a boundary case. `expected` is computed by
# scrub_text (never hand-written), so the fixture can never disagree with the
# live kernel — the golden guard catches drift.
_INPUTS = [
    # identity token classes
    "edited /Users/alice/repos/cctally-dev/bin/x here",       # path literal
    "cache ~/.claude/projects/-Users-alice-repos-cctally-dev/x.jsonl",  # dash-encoded
    "the cctally-dev repo",                                    # label (bounded)
    "home /Users/alice done",                                  # home dir
    "hi alice bye",                                            # username (bounded)
    # one per production secret pattern (8)
    "Authorization: Bearer sometoken1234567890",              # authorization-header
    "Bearer abcdefghijklmnop1234",                            # bearer-token
    "key sk-ant-api03-abcdefgh1234 end",                      # anthropic-key
    "key sk-" + "a" * 24 + " end",                            # generic-sk-key
    "tok ghp_" + "A" * 20,                                    # github-token
    "tok github_pat_" + "B" * 20,                             # github-token (alt prefix)
    "aws AKIA" + "C" * 16 + " end",                           # aws-access-key
    "slack xoxb-1234567890-abc end",                          # slack-token
    'password = "hunter2secret"',                             # secret-assignment
    # idempotence + boundary stress
    "project /Volumes/EXT/repos/project again",               # idempotence (no cascade)
    "project-9 and project here",                             # boundary (generated token safe)
    # a full stop or hyphen behind a name (#1273): ends it, then does not
    "Ask alice. Open cctally-dev.\nThen alice... project...done, alice--then",
    '"alice." (cctally-dev.) _Ask alice._ cctally-dev-*',
    "alice.py cctally-dev.git alice-other cctally-dev-web project-9.",
    "alice_x _alice_ alice.__init__ .alice -alice.",
    "alice.sk-ant-abcdefgh1234 alice.[REDACTED:anthropic-key]",
    # combined: identity + secret in one string (order matters)
    "in /Users/alice/repos/cctally-dev the key sk-ant-abcdefgh1234",
    *_PREFIXED_KEY_INPUTS,
]


_KEY_WORD_ROOTS = {f"/Users/al/{name}": name for name in (
    "token", "secret", "password", "passwd", "api-key", "Bearer", "Authorization",
    "REDACTED", "task-management-dashboard-app", "Bob's App")}
_KEY_WORD_INPUTS = [
    "token: abcdefghijk secret=abcdefghijk api-key = 'abc defghijk'; passwd:\tabcdefghijk",
    "/Users/al/token: abcdefghijk\n-Users-al-password=abcdefghijk",
    "Authorization: Basic abcdefghijk\nBearer abcdefghijk012345, Bearer al+abcdefghij0123",
    "password: al!! password: al.",                            # shorter, longer
    "AKIA" + "C" * 16 + ' [REDACTED:aws-access-key] REDACTED password="abcdefghijk";',
    "task-management-dashboard-app task-management-unknown-service",
    "secret: /Users/al/Bob's App/key.pem token=Bob's App/x y",  # a blank in a name
    "\u00e9token=abcdef \u5bc6secret: abcdef xtoken=abcdef",    # a letter outside ASCII
    "secret: token: abcdefghijk",
    "token: password = abcdefghijk\nsrc/token:12:secret : 'abc defghijk'",
    "Bearer 0123456789abcdef/token = abcdefghijk \u0130token=abcdef",
    *_PREFIXED_KEY_INPUTS,
]


def _group(roots, home_dirs, usernames, inputs) -> dict:
    plan = anon.build_anon_plan(
        project_roots=roots, home_dirs=home_dirs, usernames=usernames)
    cases = [{"input": s, "expected": anon.scrub_text(s, plan)} for s in inputs]
    return {"plan": anon.plan_to_wire(plan), "cases": cases}


def build_fixture() -> dict:
    return {**_group(_PROJECT_ROOTS, _HOME_DIRS, _USERNAMES, _INPUTS),
            "keyWordNames": _group(
                _KEY_WORD_ROOTS, ["/Users/al"], ["al"], _KEY_WORD_INPUTS)}


def dumps_fixture(fixture: dict) -> str:
    """The single serialization shape — used by BOTH this generator and the
    pytest golden guard, so a byte-compare is meaningful."""
    return json.dumps(fixture, indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE_PATH.write_text(dumps_fixture(build_fixture()), encoding="utf-8")
    print(str(FIXTURE_PATH))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
