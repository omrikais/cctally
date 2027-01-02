import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { __clearAnonPlanCache, fetchAnonPlan, scrubText, type AnonWirePlan } from './anonScrub';

// spec §8.4 — the cross-language parity fixture is GENERATED from the production
// SECRET_PATTERNS + a fixed identity plan (bin/build-anon-parity-fixture.py) and
// golden-guarded on the Python side. Running the TS applier over the SAME
// inputs/expected executes every PRODUCTION secret pattern in the JS runtime, so
// a Python/JS drift is a test failure here — not a silent leak.
// Resolve from cwd (a real fs path, unlike import.meta.url under vitest —
// mirrors markerParity.test.ts). vitest runs with cwd = dashboard/web.
interface ParityGroup { plan: AnonWirePlan; cases: { input: string; expected: string }[] }
const fixture = JSON.parse(
  readFileSync(resolve(process.cwd(), '../../tests/fixtures/anon/parity.json'), 'utf8'),
) as ParityGroup & { keyWordNames: ParityGroup };

describe('anonScrub parity fixture (TS applier == Python kernel)', () => {
  it('has cases', () => {
    expect(fixture.cases.length).toBeGreaterThan(10);
  });
  for (const { plan, cases } of [fixture, fixture.keyWordNames]) {
    for (const c of cases) {
      it(`scrubs ${JSON.stringify(c.input).slice(0, 48)}`, () => {
        expect(scrubText(c.input, plan)).toBe(c.expected);
      });
    }
  }
});

// #1273 — what may follow a bare name. The expected texts are written by hand,
// here and in tests/test_conversation_anon.py: the parity fixture takes its
// expected texts from the Python rule, so it cannot prove that the rule is
// right. A wrong rule puts a user name or a project name on the clipboard, or
// cuts up a file name.
describe('a name and what follows it', () => {
  const plan: AnonWirePlan = {
    tokens: [
      { text: 'marmaduke', replacement: 'user', bounded: true },
      { text: 'acme-red', replacement: 'project-1', bounded: true },
      { text: 'project', replacement: 'project-2', bounded: true },
    ],
    patterns: [],
  };

  it.each([
    ['Ask marmaduke.', 'Ask user.'],
    ['Work in acme-red.', 'Work in project-1.'],
    ['Ask marmaduke.\nOpen acme-red.\n', 'Ask user.\nOpen project-1.\n'],
    ['marmaduke... acme-red...then', 'user... project-1...then'],
    ['marmaduke--then acme-red -', 'user--then project-1 -'],
    ['"marmaduke." (acme-red.) **marmaduke.**', '"user." (project-1.) **user.**'],
    ['_Ask marmaduke._ __Open acme-red.__', '_Ask user._ __Open project-1.__'],
    ['marmaduke- acme-red-* acme-red-', 'user- project-1-* project-1-'],
  ])('replaces %j', (text, expected) => {
    expect(scrubText(text, plan)).toBe(expected);
    expect(scrubText(expected, plan)).toBe(expected);
  });

  it.each([
    'marmaduke.py', 'acme-red.git/config', 'marmaduke-other', 'acme-red-blue',
    'marmaduke_x', '_marmaduke_', 'marmaduke.__init__', 'acme-red-_x',
    'marmaduke2', '.marmaduke', '-marmaduke.', 'project-9', 'project-9.',
  ])('keeps %j', (text) => {
    expect(scrubText(text, plan)).toBe(text);
  });

  it('does not change a name before a redacted secret the second time', () => {
    const once = scrubText('alice.sk-ant-abcdefgh1234', fixture.plan);
    expect(once).toBe('alice.[REDACTED:anthropic-key]');
    expect(scrubText(once, fixture.plan)).toBe(once);
  });
});

// #1274 — a secret stays hidden whatever a project or the user is called. Written
// by hand for the same reason. A wrong order puts a password on the clipboard.
describe('a secret and the names around it', () => {
  const planFor = (names: string[], user = 'marmaduke'): AnonWirePlan => ({
    tokens: [
      ...names.map((name, i) => ({
        text: `/Users/${user}/repos/${name}`, replacement: `project-${i + 1}`, bounded: false,
      })),
      { text: `/Users/${user}`, replacement: '~', bounded: false },
      ...names.map((name, i) => ({ text: name, replacement: `project-${i + 1}`, bounded: true })),
      { text: user, replacement: 'user', bounded: true },
    ].sort((a, b) => b.text.length - a.text.length),
    patterns: fixture.plan.patterns,
  });
  const twice = (text: string, plan: AnonWirePlan) => {
    const once = scrubText(text, plan);
    expect(scrubText(once, plan)).toBe(once);
    return once;
  };
  const keyWords = ['token', 'secret', 'password', 'passwd', 'api-key', 'api_key', 'apikey'];

  it.each([
    ...keyWords.flatMap((word) => [
      [word, '{}: abcdefghijk now', '{}: [REDACTED:secret-assignment] now'],
      [word, '{} = "abc defghijk";', '{} = [REDACTED:secret-assignment];'],
      [word, '/Users/marmaduke/repos/{}: abcdefghijk', '{}: [REDACTED:secret-assignment]'],
    ]),
    ['Authorization', '{}: Basic abcdefghijk now', '{}: [REDACTED:authorization-header]'],
    ['Bearer', '{} abcdefghijk012345 now', '{} [REDACTED:bearer-token] now'],
  ])('hides the value when a project or the user is called %s: %j', (word, text, once) => {
    const raw = text.replace('{}', word);
    expect(twice(raw, planFor([word]))).toBe(once.replace('{}', 'project-1'));
    if (!text.startsWith('/')) expect(twice(raw, planFor(['acme-red'], word))).toBe(once.replace('{}', 'user'));
  });

  it.each([
    ['alice', 'Bearer alice+0123456789', 'Bearer [REDACTED:bearer-token]'],
    ['marmaduke', 'password: marmaduke.', 'password: [REDACTED:secret-assignment]'],
    ['al', 'password: al!!', 'password: [REDACTED:secret-assignment]'],
    ['ma', 'mask-rcnn-resnet50-fpn-coco', 'ma[REDACTED:generic-sk-key]'],
  ])('handles a name inside a secret (user %s): %j', (user, text, once) => {
    expect(twice(text, planFor(['acme-red'], user))).toBe(once);
  });

  it.each([
    ['task-management-dashboard-app is at /Users/marmaduke/repos/task-management-dashboard-app/src',
      'project-2 is at project-2/src'],
    ["secret: /Users/marmaduke/repos/Bob's App/key.pem now", 'secret: [REDACTED:secret-assignment] now'],
    ["token: Bob's App/key.pem now", 'project-3: [REDACTED:secret-assignment] now'],
  ])('does not cut a name: %j', (text, once) => {
    expect(twice(text, planFor(["Bob's App", 'task-management-dashboard-app', 'token']))).toBe(once);
  });

  it.each(['REDACTED', 'aws-access-key', 'secret-assignment'])('keeps the markers whole with a project %s', (name) => {
    const plan = planFor([name]);
    expect(twice(`id AKIA${'A'.repeat(16)}`, plan)).toBe('id [REDACTED:aws-access-key]');
    expect(twice('password = "hunter2hunter2";', plan)).toBe('password = [REDACTED:secret-assignment];');
  });

  it('treats an accented letter and a second key word like the Python rule', () => {
    const plan = planFor(['acme-red']);
    const hidden = '[REDACTED:secret-assignment]';
    expect(twice('\u00e9token=abcdef xtoken=abcdef', plan)).toBe(`\u00e9token=${hidden} xtoken=${hidden}`);
    expect(twice('\u0130token=abcdef', plan)).toBe(`\u0130token=${hidden}`);
    expect(twice('Secret: token: abcdefghijk now', plan)).toBe(`Secret: ${hidden} ${hidden} now`);
    expect(twice('token: password = abcdefghijk now', planFor(['token']))).toBe(`project-1: ${hidden} = ${hidden} now`);
    expect(twice('Bearer 0123456789abcdef/token = abcdefghijk', plan)).toBe(`Bearer [REDACTED:bearer-token] = ${hidden}`);
    expect(twice('password = "my token=" + name + "abcdefghijk"', plan)).toBe(`password = ${hidden} + name + "abcdefghijk"`);
    expect(twice('password: token=token= abcdefghijk', plan)).toBe(`password: ${hidden} ${hidden}`);
  });

  // #1276 — a key word with a prefix or in quotes. `[1]` stands for the marker.
  // A wrong rule puts the password of an environment variable or of a JSON file
  // on the clipboard, or hides ordinary code.
  it.each([
    ['DB_PASSWORD = hunter2hunter2 now', 'DB_PASSWORD = [1] now'],
    ['db_password := hunter2hunter2', 'db_password := [1]'],
    ['PGPASSWORD=hunter2hunter2 psql', 'PGPASSWORD=[1] psql'],
    ['{"password": "hunter2hunter2"}', '{"password": [1]}'],
    ["clientSecret: 'abcdefghijk',", 'clientSecret: [1],'],
    ['{"Authorization": "Basic aHVudGVyMg=="}', '{"Authorization": [1]}'],
    ['os.environ["DB_PASSWORD"] = "hunter2hunter2"', 'os.environ["DB_PASSWORD"] = [1]'],
    ['"{\\"password\\": \\"hunter2hunter2\\"}"', '"{\\"password\\": [1]}"'],
    ['{"password": "ab\\"cdefgh"}', '{"password": [1]}'],
    ['SECRET_KEY = b"hunter2hunter2"', 'SECRET_KEY = [1]'],
    ["'password' => 'hunter2hunter2',", "'password' => [1],"],
    ['client_secret: string = "hunter2hunter2";', 'client_secret: [1];'],
    ['clientSecret: string | null = "abcdefghijk"', 'clientSecret: [1]'],
    ['{db_password: hunter2hunter2, user = "administrator"}', '{db_password: [1] user = "administrator"}'],
    ['{"cmd": "cat <<E\\npassword: hunter2hunter2 \\nE"}', '{"cmd": "cat <<E\\npassword: [1] \\nE"}'],
    ['echo "client_secret: c2VjcmV0cGFzc3dvcmRmb3J0ZXN0cw=" >> config.yml',
      'echo "client_secret: [1]" >> config.yml'],
    ['"db_password": "abc, secret: "hunter2hunter2"', '"db_password": [1]'],
    ['token: BUILD_RELEASE_GITHUB_TOKEN = abcdefghijk', 'token: [1] = [1]'],
    ['token: AWS_SECRET_ACCESS_KEY = abcdefghijk', 'token: [1] = [1]'],
    ['password: x,my_secret_access_key:SecretStr = "abcdefghijk"', 'password: [1]'],
  ])('hides the value behind a prefixed or quoted key word: %j', (text, once) => {
    const expected = once.replaceAll('[1]', '[REDACTED:secret-assignment]');
    expect(twice(text, planFor(['acme-red']))).toBe(expected);
    expect(twice(text, { tokens: [], patterns: fixture.plan.patterns })).toBe(expected);
  });

  it.each([
    'max_tokens: 200000', 'next_token = parse_expression(x)', 'GITHUB_TOKEN=$(gh auth token)',
    'csrfToken: string', '"page_token": page_token', 'if next_token == other_value:',
  ])('keeps %j', (text) => {
    expect(twice(text, planFor(['acme-red']))).toBe(text);
  });
});

describe('anon plan request cache identity', () => {
  afterEach(() => {
    __clearAnonPlanCache();
    vi.unstubAllGlobals();
  });

  it('does not share an in-flight plan between same-key Claude and Codex refs', async () => {
    const emptyPlan = { tokens: [], patterns: [] };
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => emptyPlan });
    vi.stubGlobal('fetch', fetchMock);

    await Promise.all([
      fetchAnonPlan({ source: 'claude', key: 'v1.same' }),
      fetchAnonPlan({ source: 'codex', key: 'v1.same' }),
    ]);

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock).toHaveBeenNthCalledWith(1, '/api/conversation/v1.same/anon-map');
    expect(fetchMock).toHaveBeenNthCalledWith(2, '/api/conversation/v1.same/anon-map');
  });
});
