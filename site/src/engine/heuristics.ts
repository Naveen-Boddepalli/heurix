import type {
  ContainerContext,
  DeploymentTarget,
  DriftFinding,
  HeurixPolicy,
  LanguageContext,
  MonorepoPackage,
  ProjectContext,
  ScanResult,
  ServiceRequirement,
  VirtualFile,
} from './types';

const SENSITIVE_KEYWORDS = [
  'SECRET',
  'PASSWORD',
  'TOKEN',
  'KEY',
  'AUTH',
  'PRIVATE',
  'CREDENTIAL',
  'CERT',
  'URL',
  'URI',
  'DSN',
  'CONN',
  'WEBHOOK',
  'SESSION',
];

/** Deployment-only secret prefixes: kept out of test jobs and k8s/secret.yaml. */
const DEPLOYMENT_SECRET_PREFIXES = ['VERCEL_', 'FIREBASE_', 'AWS_', 'DOCKER_'];

function isDeploymentSecret(key: string): boolean {
  const upper = key.toUpperCase();
  return DEPLOYMENT_SECRET_PREFIXES.some((p) => upper.startsWith(p));
}

/** Default action refs, mirroring ACTION_VERSIONS in synthesizers/github_actions.py. */
export const ACTION_VERSIONS: Record<string, string> = {
  'actions/checkout': 'v7',
  'astral-sh/setup-uv': 'v10.4.0',
  'actions/setup-python': 'v7.1.0',
  'snok/install-poetry': 'v1',
  'pnpm/action-setup': 'v6',
  'actions/setup-node': 'v7',
  'oven-sh/setup-bun': 'v2',
  'dtolnay/rust-toolchain': 'stable',
  'Swatinem/rust-cache': 'v2',
  'actions/setup-go': 'v7',
  'golangci/golangci-lint-action': 'v9',
  'amondnet/vercel-action': 'v25',
  'FirebaseExtended/action-hosting-deploy': 'v0',
};

function uses(repo: string): string {
  return `        uses: ${repo}@${ACTION_VERSIONS[repo] ?? 'v4'}`;
}

/** Quote a YAML scalar when it starts with a character YAML would misread. */
function yamlScalar(value: string): string {
  return /^[*!&{}[\]|>@`'"%#,?:-]/.test(value) || /: | #/.test(value)
    ? `'${value.replace(/'/g, "''")}'`
    : value;
}

// --------------------------------------------------------------------------
// Minimal `.heurix.toml` reader (sections, strings, booleans, string arrays)
// --------------------------------------------------------------------------

type TomlValue = string | boolean | number | string[];

function parseTomlValue(raw: string, lineNo: number): TomlValue {
  const v = raw.trim();
  if (v === 'true' || v === 'false') return v === 'true';
  if (/^-?\d+$/.test(v)) return Number(v);
  const str = v.match(/^"((?:[^"\\]|\\.)*)"$/) ?? v.match(/^'([^']*)'$/);
  if (str) return str[1];
  if (v.startsWith('[') && v.endsWith(']')) {
    const inner = v.slice(1, -1).trim();
    if (!inner) return [];
    const items: string[] = [];
    const re = /\s*(?:"((?:[^"\\]|\\.)*)"|'([^']*)')\s*(?:,|$)/y;
    let m: RegExpExecArray | null;
    let consumed = 0;
    while (consumed < inner.length && (m = re.exec(inner))) {
      items.push(m[1] ?? m[2]);
      consumed = re.lastIndex;
    }
    if (consumed < inner.trim().length) {
      throw new Error(`line ${lineNo}: arrays may only contain quoted strings`);
    }
    return items;
  }
  throw new Error(`line ${lineNo}: invalid value '${v}'`);
}

function stripTomlComment(line: string): string {
  let inStr: string | null = null;
  for (let i = 0; i < line.length; i += 1) {
    const ch = line[i];
    if (inStr) {
      if (ch === inStr && line[i - 1] !== '\\') inStr = null;
    } else if (ch === '"' || ch === "'") {
      inStr = ch;
    } else if (ch === '#') {
      return line.slice(0, i);
    }
  }
  return line;
}

export function parseHeurixToml(text: string): Record<string, Record<string, TomlValue>> {
  const out: Record<string, Record<string, TomlValue>> = { '': {} };
  let section = '';
  const lines = text.split('\n');
  for (let i = 0; i < lines.length; i += 1) {
    let line = stripTomlComment(lines[i]).trim();
    if (!line) continue;
    const header = line.match(/^\[\s*([A-Za-z0-9_.-]+)\s*\]$/);
    if (header) {
      section = header[1];
      out[section] ??= {};
      continue;
    }
    const eq = line.indexOf('=');
    if (eq === -1) throw new Error(`line ${i + 1}: expected 'key = value'`);
    const key = line.slice(0, eq).trim().replace(/^"|"$/g, '');
    let value = line.slice(eq + 1).trim();
    // Multi-line arrays
    if (value.startsWith('[') && !value.endsWith(']')) {
      const start = i + 1;
      while (i + 1 < lines.length && !value.endsWith(']')) {
        i += 1;
        line = stripTomlComment(lines[i]).trim();
        value += ` ${line}`;
      }
      if (!value.endsWith(']')) throw new Error(`line ${start}: unterminated array`);
      value = value.replace(/,\s*]$/, ']');
    }
    if (!key) throw new Error(`line ${i + 1}: missing key`);
    out[section][key] = parseTomlValue(value, i + 1);
  }
  return out;
}

function emptyPolicy(): HeurixPolicy {
  return {
    source: null,
    error: null,
    runner: null,
    includeK8s: null,
    asksForK8s: false,
    includeDependabot: true,
    paths: null,
    pathsIgnore: [],
    timeoutMinutes: 60,
    imageTag: null,
    overrides: {},
  };
}

function asStringList(v: TomlValue | undefined, key: string): string[] | null {
  if (v === undefined) return null;
  if (typeof v === 'string') return [v];
  if (Array.isArray(v)) return Array.from(new Set(v));
  throw new Error(`[ci].${key} must be a string or a list of strings`);
}

function loadPolicy(indexer: VirtualRepoIndexer): HeurixPolicy {
  const policy = emptyPolicy();
  // Manifests an earlier `hx generate` wrote count as asking for Kubernetes (mirrors _has_heurix_k8s_output).
  policy.asksForK8s = indexer.files.some(
    (f) =>
      f.startsWith('k8s/') &&
      /\.ya?ml$/.test(f) &&
      (indexer.readText(f) ?? '').slice(0, 200).includes('Synthesized deterministically by Heurix'),
  );
  const raw = indexer.readText('.heurix.toml');
  if (raw === null) return policy;
  policy.source = '.heurix.toml';
  try {
    const doc = parseHeurixToml(raw);
    const engine = doc.engine ?? {};
    const ci = doc.ci ?? {};
    const k8s = doc.kubernetes ?? doc.k8s ?? {};
    if (typeof engine.runner === 'string' && engine.runner.trim()) policy.runner = engine.runner.trim();
    if (typeof ci.include_k8s === 'boolean') policy.includeK8s = ci.include_k8s;
    if (ci.include_k8s === true || Object.keys(k8s).length > 0) policy.asksForK8s = true;
    if (typeof ci.include_dependabot === 'boolean') policy.includeDependabot = ci.include_dependabot;
    policy.paths = asStringList(ci.paths, 'paths');
    policy.pathsIgnore = asStringList(ci.paths_ignore ?? ci['paths-ignore'], 'paths_ignore') ?? [];
    if (ci.timeout_minutes !== undefined) {
      const t = ci.timeout_minutes;
      if (typeof t !== 'number' || !Number.isInteger(t) || t < 1 || t > 360) {
        throw new Error('[ci].timeout_minutes must be a whole number from 1 to 360');
      }
      policy.timeoutMinutes = t;
    }
    if (typeof k8s.image_tag === 'string') policy.imageTag = k8s.image_tag;
    for (const [lang, val] of Object.entries(doc.overrides ?? {})) {
      if (typeof val === 'string' || typeof val === 'number') policy.overrides[lang] = String(val);
    }
  } catch (err) {
    return { ...emptyPolicy(), source: '.heurix.toml', error: (err as Error).message };
  }
  return policy;
}

class VirtualRepoIndexer {
  private fileMap: Map<string, string>;
  public files: string[];

  constructor(virtualFiles: VirtualFile[]) {
    this.fileMap = new Map();
    for (const f of virtualFiles) {
      if (f.enabled) {
        this.fileMap.set(f.path, f.content);
      }
    }
    this.files = Array.from(this.fileMap.keys());
  }

  hasFile(path: string): boolean {
    return this.fileMap.has(path);
  }

  readText(path: string): string | null {
    return this.fileMap.get(path) ?? null;
  }

  findBySuffix(suffix: string): string[] {
    return this.files.filter((f) => f.endsWith(suffix));
  }

  findByName(filename: string): string[] {
    return this.files.filter((f) => f === filename || f.endsWith(`/${filename}`));
  }
}

function addServiceIfMissing(context: ProjectContext, svc: ServiceRequirement, explain: string): void {
  if (!context.services.some((s) => s.name === svc.name)) {
    context.services.push(svc);
    context.explain_log.push(explain);
  }
}

function addSecretIfMissing(context: ProjectContext, secret: string): void {
  if (!context.required_secrets.includes(secret)) {
    context.required_secrets.push(secret);
  }
}

const PY_MANIFESTS = ['pyproject.toml', 'requirements.txt', 'Pipfile', 'setup.py', 'setup.cfg', 'uv.lock', 'poetry.lock'];
const PY_CI_GROUPS = ['dev', 'test', 'tests', 'testing', 'lint', 'linting'];
const PY_DEV_REQUIREMENTS = [
  'requirements-dev.txt',
  'requirements_dev.txt',
  'dev-requirements.txt',
  'requirements-test.txt',
  'requirements_test.txt',
  'test-requirements.txt',
  'requirements/dev.txt',
  'requirements/development.txt',
  'requirements/test.txt',
  'requirements/tests.txt',
  'requirements/testing.txt',
];
const PYTEST_FILE_RE = /^(?:test_.*|.*_test)\.py$/;
const UNITTEST_FILE_RE = /^test.*\.py$/;

function baseName(path: string): string {
  return path.slice(path.lastIndexOf('/') + 1);
}

/** Requirement files pip reads, following `-r` includes relative to each file (mirrors _requirements_closure). */
function requirementsClosure(indexer: VirtualRepoIndexer, paths: string[]): string[] {
  const seen: string[] = [];
  const visit = (path: string) => {
    if (seen.includes(path) || !indexer.hasFile(path)) return;
    seen.push(path);
    const dir = path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : '';
    for (const line of (indexer.readText(path) ?? '').split('\n')) {
      const m = line.replace(/(^|\s)#.*$/, '').trim().match(/^(?:-r|--requirement)(?:\s*=\s*|\s*)(\S+)$/);
      if (!m || m[1].includes('://')) continue;
      const parts = [...(dir ? dir.split('/') : []), ...m[1].split('/')];
      const out: string[] = [];
      for (const part of parts) {
        if (part === '..') out.pop();
        else if (part && part !== '.') out.push(part);
      }
      visit(out.join('/'));
    }
  };
  paths.forEach(visit);
  return seen;
}

/** Top-level keys of a TOML table, read as text: the group names under `[dependency-groups]`. */
function tomlTableKeys(text: string, header: string): string[] {
  const lines = text.split('\n');
  const start = lines.findIndex((l) => l.trim() === header);
  if (start < 0) return [];
  const keys: string[] = [];
  for (const line of lines.slice(start + 1)) {
    if (/^\s*\[/.test(line)) break;
    const m = line.match(/^([A-Za-z0-9_.-]+)\s*=/);
    if (m) keys.push(m[1]);
  }
  return keys;
}

/** pyproject.toml without its `[tool.*]` tables, except the ones that list dependencies. */
function pyprojectDependencyText(text: string): string {
  let keep = true;
  return text
    .split('\n')
    .filter((line) => {
      const header = line.trim().match(/^\[([^\]]+)\]$/);
      if (header) keep = !header[1].startsWith('tool.') || /^tool\.(?:poetry|uv)\b/.test(header[1]);
      return keep;
    })
    .join('\n');
}

function detectPython(indexer: VirtualRepoIndexer, context: ProjectContext): void {
  const pyFiles = indexer.findBySuffix('.py');
  const hasManifest = PY_MANIFESTS.some((f) => indexer.hasFile(f));
  if (!hasManifest && !indexer.hasFile('.python-version') && pyFiles.length === 0) return;

  context.explain_log.push('Analyzing Python ecosystem...');

  // A test step that collects nothing fails the job: pytest and, since Python 3.12, unittest exit 5.
  const testFiles = pyFiles.filter((f) => PYTEST_FILE_RE.test(baseName(f)) || UNITTEST_FILE_RE.test(baseName(f)));
  const discoverable = (path: string) => {
    const dirs = path.split('/').slice(0, -1);
    return dirs.every((_, i) => indexer.hasFile(`${dirs.slice(0, i + 1).join('/')}/__init__.py`));
  };
  const pytestStyle = testFiles.some((f) => PYTEST_FILE_RE.test(baseName(f)));
  const unittestStyle = testFiles.some((f) => UNITTEST_FILE_RE.test(baseName(f)) && discoverable(f));
  if (!hasManifest && !pytestStyle && !unittestStyle) {
    context.explain_log.push(
      'Found Python files but no pyproject.toml, requirements.txt, setup.py, Pipfile or test files at the repository root; skipping the root Python job'
    );
    return;
  }

  let runtimeVersion = '3.12';
  let versionSource = 'default';

  const pyVerFile = indexer.readText('.python-version');
  const toolVerFile = indexer.readText('.tool-versions');
  const runtimeTxt = indexer.readText('runtime.txt')?.match(/python-(\d+\.\d+)/);
  const pyproject = indexer.readText('pyproject.toml');

  if (pyVerFile) {
    const match = pyVerFile.trim().match(/(\d+\.\d+)/);
    if (match) {
      runtimeVersion = match[1];
      versionSource = '.python-version';
    }
  } else if (toolVerFile) {
    const match = toolVerFile.match(/python\s+(\d+\.\d+)/);
    if (match) {
      runtimeVersion = match[1];
      versionSource = '.tool-versions';
    }
  } else if (runtimeTxt) {
    runtimeVersion = runtimeTxt[1];
    versionSource = 'runtime.txt';
  } else if (pyproject) {
    const reqMatch = pyproject.match(/(?:requires-python|python)\s*=\s*["'][^"']*?(\d+\.\d+)/);
    if (reqMatch) {
      runtimeVersion = reqMatch[1];
      versionSource = 'pyproject.toml';
    }
  }

  context.explain_log.push(`Detected Python ${runtimeVersion} (via ${versionSource})`);

  let packageManager = 'pip';
  let installCmd = '';
  let pipInstall = false;
  let cacheDependencyPath: string | null = null;
  let requirementFiles: string[] = [];
  // Text of what the install puts in the environment, to tell installed tools from configured ones.
  let installedText = '';

  const hasExtras = pyproject?.includes('[project.optional-dependencies]') ?? false;
  const groups = pyproject ? tomlTableKeys(pyproject, '[dependency-groups]') : [];
  const ciGroups = PY_CI_GROUPS.filter((g) => groups.includes(g));

  if (indexer.hasFile('uv.lock') || pyproject?.includes('[tool.uv]')) {
    // uv installs the `dev` group by default; never `--all-groups` (mirrors _uv_sync).
    packageManager = 'uv';
    const flags = [
      ...(hasExtras ? ['--all-extras'] : []),
      ...ciGroups.filter((g) => g !== 'dev').map((g) => `--group ${g}`),
    ];
    installCmd = ['uv sync', ...(indexer.hasFile('uv.lock') ? ['--frozen'] : []), ...flags].join(' ');
    installedText = pyprojectDependencyText(pyproject ?? '');
    context.explain_log.push(`Detected Package Manager: uv (via ${indexer.hasFile('uv.lock') ? 'uv.lock' : 'pyproject.toml [tool.uv]'})`);
  } else if (indexer.hasFile('poetry.lock')) {
    packageManager = 'poetry';
    installCmd = 'poetry install --no-interaction';
    installedText = pyprojectDependencyText(pyproject ?? '');
    context.explain_log.push('Detected Package Manager: poetry (via poetry.lock)');
  } else if (indexer.hasFile('Pipfile.lock') || indexer.hasFile('Pipfile')) {
    packageManager = 'pipenv';
    // The runner has no pipenv, and `pipenv install` leaves out [dev-packages] (mirrors python_detector.py).
    installCmd = indexer.hasFile('Pipfile.lock')
      ? 'pip install pipenv && pipenv install --deploy --dev'
      : 'pip install pipenv && pipenv install --dev';
    installedText = indexer.readText('Pipfile') ?? '';
    cacheDependencyPath = indexer.hasFile('Pipfile.lock') ? 'Pipfile.lock' : null;
    context.explain_log.push('Detected Package Manager: pipenv (via Pipfile)');
  } else if (indexer.hasFile('requirements.txt')) {
    pipInstall = true;
    const files = ['requirements.txt'];
    requirementFiles = requirementsClosure(indexer, files);
    for (const candidate of PY_DEV_REQUIREMENTS) {
      if (indexer.hasFile(candidate) && !requirementFiles.includes(candidate)) {
        files.push(candidate);
        requirementFiles = requirementsClosure(indexer, files);
      }
    }
    installCmd = `pip install ${files.map((f) => `-r ${f}`).join(' ')}`;
    cacheDependencyPath = 'requirements.txt';
    installedText = requirementFiles
      .map((f) => indexer.readText(f) ?? '')
      .join('\n')
      .split('\n')
      .filter((l) => !l.trim().startsWith('-'))
      .join('\n');
    context.explain_log.push(`Detected Package Manager: pip (via ${requirementFiles.join(', ')})`);
  } else if (pyproject) {
    pipInstall = true;
    const extra = /^dev\s*=/m.test(pyproject) && hasExtras ? 'dev' : /^test\s*=/m.test(pyproject) && hasExtras ? 'test' : null;
    const parts = ['pip install', extra ? `-e '.[${extra}]'` : '-e .', ...ciGroups.map((g) => `--group ${g}`)];
    installCmd = parts.join(' ');
    // `pip install --group` (PEP 735) needs pip 25.1 or newer.
    if (ciGroups.length) installCmd = `python -m pip install --upgrade pip && ${installCmd}`;
    cacheDependencyPath = 'pyproject.toml';
    installedText = pyprojectDependencyText(pyproject);
    context.explain_log.push(`Detected Package Manager: pip (via pyproject.toml, cmd: ${installCmd})`);
  } else if (indexer.hasFile('setup.py')) {
    pipInstall = true;
    installCmd = 'pip install -e .';
    cacheDependencyPath = 'setup.py';
    context.explain_log.push(`Detected Package Manager: pip (via setup.py, cmd: ${installCmd})`);
  }

  const depsText = [
    ...['pyproject.toml', 'requirements.txt', 'Pipfile', 'setup.py'],
    ...requirementFiles.filter((f) => f !== 'requirements.txt'),
  ]
    .map((f) => indexer.readText(f) ?? '')
    .join('\n');
  const depsLower = depsText.toLowerCase();
  const installedLower = installedText.toLowerCase();
  const isInstalled = (name: string) => new RegExp(`(^|[\\s"',\\[])${name}(?![\\w.])`, 'm').test(installedLower);

  if (!installCmd) {
    pipInstall = true;
    installCmd = 'python -m pip install --upgrade pip';
    context.explain_log.push('No lockfile or manifest found; using minimal pip setup');
  }

  const cmdPrefix =
    packageManager === 'uv'
      ? 'uv run '
      : packageManager === 'poetry'
        ? 'poetry run '
        : packageManager === 'pipenv'
          ? 'pipenv run '
          : '';

  let framework: string | null = null;
  if (depsLower.includes('fastapi')) framework = 'FastAPI';
  else if (depsLower.includes('streamlit')) framework = 'Streamlit';
  else if (depsLower.includes('django')) framework = 'Django';
  else if (depsLower.includes('flask')) framework = 'Flask';

  if (framework) {
    context.explain_log.push(`Detected Framework: ${framework}`);
  }

  let testCmd: string | null = null;
  if (testFiles.length && depsLower.includes('django') && indexer.hasFile('manage.py') && !isInstalled('pytest-django')) {
    testCmd = `${cmdPrefix}python manage.py test`;
    context.explain_log.push('Detected Test Runner: django manage.py test');
  } else if (pytestStyle) {
    // `python -m pytest` puts the repo root on sys.path, so flat layouts import.
    testCmd = `${cmdPrefix}python -m pytest`;
    context.explain_log.push('Detected Test Runner: pytest (run as python -m pytest)');
    if (!isInstalled('pytest')) {
      if (pipInstall) installCmd += ' pytest';
      else if (packageManager === 'uv') testCmd = 'uv run --with pytest python -m pytest';
    }
  } else if (unittestStyle) {
    testCmd = `${cmdPrefix}python -m unittest discover`;
    context.explain_log.push('Detected Test Runner: unittest');
  } else {
    context.explain_log.push(
      'No Python tests for pytest or unittest to collect (test_*.py, *_test.py, or test*.py inside a package); skipping the test step'
    );
  }

  // A linter runs only when the install puts it in the environment (mirrors python_detector.py).
  let lintCmd: string | null = null;
  if (isInstalled('ruff')) {
    lintCmd = `${cmdPrefix}ruff check .`;
    context.explain_log.push('Detected Linter: ruff');
  } else if (isInstalled('flake8')) {
    lintCmd = `${cmdPrefix}flake8 .`;
    context.explain_log.push('Detected Linter: flake8');
  } else {
    const configured =
      depsText.includes('[tool.ruff') || indexer.hasFile('ruff.toml') || indexer.hasFile('.ruff.toml')
        ? 'ruff'
        : indexer.hasFile('.flake8') || depsText.includes('[tool.flake8]')
          ? 'flake8'
          : null;
    if (configured) {
      context.explain_log.push(
        `Skipping ${configured}: it is configured but isn't in the dependencies the job installs (add it to the dev dependencies to lint in CI)`
      );
    }
  }

  if (['psycopg', 'asyncpg', 'postgresql', 'pgvector'].some((d) => depsLower.includes(d))) {
    addServiceIfMissing(
      context,
      {
        name: 'postgres',
        image: 'postgres:16-alpine',
        ports: [5432],
        env: {
          POSTGRES_USER: 'test_user',
          POSTGRES_PASSWORD: 'test_password',
          POSTGRES_DB: 'test_db',
        },
        source_file: 'python dependencies',
      },
      'Inferred Backing Service: PostgreSQL 16 (via python postgres client)'
    );
  }

  if (['redis', 'aioredis', 'celery'].some((r) => depsLower.includes(r))) {
    addServiceIfMissing(
      context,
      {
        name: 'redis',
        image: 'redis:7-alpine',
        ports: [6379],
        env: {},
        source_file: 'python dependencies',
      },
      'Inferred Backing Service: Redis 7 (via python redis client/celery)'
    );
  }

  const lang: LanguageContext = {
    language: 'python',
    runtime_version: runtimeVersion,
    version_source: versionSource,
    package_manager: packageManager,
    install_cmd: installCmd,
    build_cmd: null,
    test_cmd: testCmd,
    lint_cmd: lintCmd,
    working_dir: '.',
    framework,
    confidence: versionSource !== 'default' ? 0.98 : 0.85,
    cache_dependency_path: cacheDependencyPath,
  };
  context.languages.push(lang);
}

// Mirrors node_detector._node_version_for_engines: an exact engines pin stays, a range gets
// the default line when it allows it, else the newest LTS line inside it, else its minimum.
const DEFAULT_NODE_MAJOR = 24;
const NODE_LTS_MAJORS = [26, 24, 22, 20, 18, 16, 14, 12];
type VersionParts = [number | null, number | null, number | null];

function parseVersionParts(raw: string): VersionParts | null {
  const m = raw.trim().match(/^v?(\d+)(?:\.(\d+|x|\*))?(?:\.(\d+|x|\*))?/);
  if (!m) return null;
  const parts = [m[1], m[2], m[3]].map((g) => (g !== undefined && /^\d+$/.test(g) ? Number(g) : null)) as VersionParts;
  const wildcard = parts.indexOf(null);
  if (wildcard >= 0) for (let i = wildcard; i < 3; i++) parts[i] = null;
  return parts;
}

function compareVersions(a: number[], b: number[]): number {
  for (let i = 0; i < 3; i++) if (a[i] !== b[i]) return a[i] < b[i] ? -1 : 1;
  return 0;
}

function comparatorHolds(op: string, ver: string, found: number[]): boolean | null {
  const parts = parseVersionParts(ver);
  if (!parts || parts[0] === null) return null;
  const [major, minor] = parts;
  const lower = parts.map((p) => p ?? 0);
  const nextMinorOrMajor = minor === null ? [major + 1, 0, 0] : [major, minor + 1, 0];
  const exact = parts.every((p, i) => p === null || found[i] === p);
  switch (op) {
    case '':
    case '=':
    case '==':
      return exact;
    case '!=':
      return !exact;
    case '>=':
      return compareVersions(found, lower) >= 0;
    case '>':
      return parts.includes(null) ? compareVersions(found, nextMinorOrMajor) >= 0 : compareVersions(found, lower) > 0;
    case '<=':
      return parts.includes(null) ? compareVersions(found, nextMinorOrMajor) < 0 : compareVersions(found, lower) <= 0;
    case '<':
      return compareVersions(found, lower) < 0;
    case '^': {
      const upper = major > 0 || minor === null ? [major + 1, 0, 0] : [0, minor + 1, 0];
      return compareVersions(found, lower) >= 0 && compareVersions(found, upper) < 0;
    }
    case '~':
      return compareVersions(found, lower) >= 0 && compareVersions(found, nextMinorOrMajor) < 0;
    default:
      return null;
  }
}

function majorSatisfies(major: number, spec: string): boolean {
  const found = [major, Infinity, Infinity];
  return spec.split('||').some((rawBranch) => {
    let branch = rawBranch.trim();
    const hyphen = branch.match(/^(\S+)\s+-\s+(\S+)$/);
    if (hyphen) branch = `>=${hyphen[1]} <=${hyphen[2]}`;
    branch = branch.replace(/,/g, ' ').replace(/(>=|<=|==|!=|\^|~|>|<|=)\s+/g, '$1');
    const tokens = branch.split(/\s+/).filter(Boolean);
    if (tokens.length === 0) return false;
    return tokens.every((token) => {
      const m = token.match(/^(>=|<=|==|!=|\^|~|>|<|=)?\s*(v?\d+(?:\.(?:\d+|x|\*))*)$/);
      return m !== null && comparatorHolds(m[1] ?? '', m[2], found) === true;
    });
  });
}

function nodeVersionForEngines(spec: string): string | null {
  const first = spec.match(/(\d+)/);
  if (!first) return null;
  const minimum = `${first[1]}.x`;
  if (/^\s*=?\s*v?\d+(?:\.(?:\d+|x|\*))*\s*$/i.test(spec)) return minimum;
  if (majorSatisfies(DEFAULT_NODE_MAJOR, spec)) return `${DEFAULT_NODE_MAJOR}.x`;
  const lts = NODE_LTS_MAJORS.find((major) => majorSatisfies(major, spec));
  return lts !== undefined ? `${lts}.x` : minimum;
}

function detectNode(indexer: VirtualRepoIndexer, context: ProjectContext): void {
  const indicators = ['package.json', '.nvmrc', '.node-version', 'pnpm-lock.yaml', 'yarn.lock', 'bun.lockb'];
  if (!indicators.some((f) => indexer.hasFile(f))) return;

  context.explain_log.push('Analyzing Node.js / JavaScript / TypeScript ecosystem...');

  let nodeVersion = '24.x'; // Active LTS; Node 20 is end of life
  let versionSource = 'default';

  const nvmrc = indexer.readText('.nvmrc');
  const nodeVerFile = indexer.readText('.node-version');

  if (nvmrc) {
    const m = nvmrc.trim().replace(/^v/, '').match(/^(\d+)/);
    if (m) {
      nodeVersion = `${m[1]}.x`;
      versionSource = '.nvmrc';
    }
  } else if (nodeVerFile) {
    const m = nodeVerFile.trim().replace(/^v/, '').match(/^(\d+)/);
    if (m) {
      nodeVersion = `${m[1]}.x`;
      versionSource = '.node-version';
    }
  }

  let pkgData: Record<string, unknown> = {};
  const rawPkg = indexer.readText('package.json');
  if (rawPkg) {
    try {
      pkgData = JSON.parse(rawPkg) as Record<string, unknown>;
    } catch {
      pkgData = {};
    }
  }

  const engines = pkgData.engines as Record<string, string> | undefined;
  if (versionSource === 'default' && engines?.node) {
    const engineVersion = nodeVersionForEngines(String(engines.node));
    if (engineVersion) {
      nodeVersion = engineVersion;
      versionSource = 'package.json (engines)';
    }
  }

  context.explain_log.push(`Detected Node.js ${nodeVersion} (via ${versionSource})`);

  let packageManager = 'npm';
  let installCmd = 'npm install';
  let lockfile: string | null = null;

  if (indexer.hasFile('pnpm-lock.yaml')) {
    packageManager = 'pnpm';
    installCmd = 'pnpm i --frozen-lockfile';
    lockfile = 'pnpm-lock.yaml';
    context.explain_log.push('Detected Package Manager: pnpm (via pnpm-lock.yaml)');
  } else if (indexer.hasFile('yarn.lock')) {
    packageManager = 'yarn';
    installCmd = 'yarn install --frozen-lockfile';
    lockfile = 'yarn.lock';
    context.explain_log.push('Detected Package Manager: yarn (via yarn.lock)');
  } else if (indexer.hasFile('bun.lockb') || indexer.hasFile('bun.lock')) {
    packageManager = 'bun';
    installCmd = 'bun install --frozen-lockfile';
    lockfile = indexer.hasFile('bun.lock') ? 'bun.lock' : 'bun.lockb';
    context.explain_log.push('Detected Package Manager: bun (via bun.lock)');
  } else if (indexer.hasFile('package-lock.json')) {
    packageManager = 'npm';
    installCmd = 'npm ci';
    lockfile = 'package-lock.json';
    context.explain_log.push('Detected Package Manager: npm (via package-lock.json)');
  } else {
    context.explain_log.push('Detected Package Manager: npm');
  }

  let isMonorepo = false;
  if (indexer.hasFile('pnpm-workspace.yaml')) {
    isMonorepo = true;
    context.explain_log.push('Detected Monorepo Topology: pnpm-workspace.yaml');
  } else if (indexer.hasFile('turbo.json')) {
    isMonorepo = true;
    context.explain_log.push('Detected Monorepo Topology: Turborepo (turbo.json)');
  } else if (indexer.hasFile('nx.json')) {
    isMonorepo = true;
    context.explain_log.push('Detected Monorepo Topology: Nx (nx.json)');
  } else if ('workspaces' in pkgData) {
    isMonorepo = true;
    context.explain_log.push('Detected Monorepo Topology: npm/yarn workspaces');
  }

  if (isMonorepo) {
    context.is_monorepo = true;
    const subPkgs = indexer.findByName('package.json').filter((p) => p !== 'package.json');
    for (const p of subPkgs) {
      const subDir = p.slice(0, p.lastIndexOf('/'));
      const pkgEntry: MonorepoPackage = {
        name: subDir,
        path: subDir,
        language: 'node',
        package_manager: packageManager,
      };
      context.monorepo_packages.push(pkgEntry);
    }
    if (context.monorepo_packages.length > 0) {
      context.explain_log.push(
        `Discovered ${context.monorepo_packages.length} monorepo sub-package(s): ${context.monorepo_packages
          .map((m) => m.path)
          .join(', ')}`
      );
    }
  }

  const allDeps: Record<string, string> = {
    ...((pkgData.dependencies as Record<string, string>) ?? {}),
    ...((pkgData.devDependencies as Record<string, string>) ?? {}),
  };
  const scripts = (pkgData.scripts as Record<string, string>) ?? {};
  const depNames = Object.keys(allDeps).map((k) => k.toLowerCase());

  let framework: string | null = null;
  if (depNames.includes('next')) framework = 'Next.js';
  else if (depNames.includes('nuxt')) framework = 'Nuxt';
  else if (depNames.includes('@nestjs/core')) framework = 'NestJS';
  else if (depNames.includes('express')) framework = 'Express';
  else if (depNames.includes('vite')) framework = 'Vite';

  if (framework) {
    context.explain_log.push(`Detected Framework: ${framework}`);
  }

  const runPrefix =
    packageManager === 'pnpm'
      ? 'pnpm '
      : packageManager === 'yarn'
        ? 'yarn '
        : packageManager === 'bun'
          ? 'bun run '
          : 'npm run ';

  const buildCmd = scripts.build ? `${runPrefix}build` : null;
  const lintCmd = scripts.lint ? `${runPrefix}lint` : null;
  let testCmd: string | null = null;
  if (scripts.test) {
    testCmd = packageManager === 'npm' ? 'npm test' : `${runPrefix}test`;
    context.explain_log.push(`Detected Test Script: ${testCmd}`);
  } else if (depNames.includes('vitest')) {
    testCmd = 'npx vitest run';
  } else if (depNames.includes('jest')) {
    testCmd = 'npx jest';
  }

  if (['pg', 'prisma', '@prisma/client', 'typeorm'].some((d) => depNames.includes(d))) {
    addServiceIfMissing(
      context,
      {
        name: 'postgres',
        image: 'postgres:16-alpine',
        ports: [5432],
        env: {
          POSTGRES_USER: 'test_user',
          POSTGRES_PASSWORD: 'test_password',
          POSTGRES_DB: 'test_db',
        },
        source_file: 'package.json',
      },
      'Inferred Backing Service: PostgreSQL 16 (via package.json)'
    );
  }

  if (['redis', 'ioredis', 'bullmq'].some((r) => depNames.includes(r))) {
    addServiceIfMissing(
      context,
      {
        name: 'redis',
        image: 'redis:7-alpine',
        ports: [6379],
        env: {},
        source_file: 'package.json',
      },
      'Inferred Backing Service: Redis 7 (via package.json)'
    );
  }

  if (['mongoose', 'mongodb'].some((m) => depNames.includes(m))) {
    addServiceIfMissing(
      context,
      {
        name: 'mongodb',
        image: 'mongo:7',
        ports: [27017],
        env: {},
        source_file: 'package.json',
      },
      'Inferred Backing Service: MongoDB 7 (via package.json)'
    );
  }

  context.languages.push({
    language: 'node',
    runtime_version: nodeVersion,
    version_source: versionSource,
    package_manager: packageManager,
    install_cmd: installCmd,
    build_cmd: buildCmd,
    test_cmd: testCmd,
    lint_cmd: lintCmd,
    working_dir: '.',
    framework,
    confidence: versionSource !== 'default' ? 0.98 : 0.88,
    cache_dependency_path: lockfile,
  });
}

/**
 * Where the project shows it keeps clippy clean (a workflow step that runs clippy, other than the
 * `Lint code (rust)` step Heurix generates; clippy.toml / .clippy.toml; `[lints.clippy]` or
 * `[workspace.lints.clippy]`), or null; mirrors _clippy_lint_cmd in detectors/rust_detector.py.
 * Without one, `-D warnings` fails the job as soon as a Rust release adds lints.
 */
function clippySource(indexer: VirtualRepoIndexer): string | null {
  for (const path of indexer.files) {
    if (!path.startsWith('.github/workflows/') || !/\.ya?ml$/.test(path)) continue;
    const steps = (indexer.readText(path) ?? '').split(/\n(?=\s*-\s)/);
    const runsClippy = steps.some(
      (step) =>
        !/^\s*-?\s*name:\s*["']?Lint code \(rust\)["']?\s*$/im.test(step) &&
        /^\s*-?\s*(?:run|uses):.*\bclippy\b/m.test(step)
    );
    if (runsClippy) return path;
  }
  const config = ['clippy.toml', '.clippy.toml'].find((name) => indexer.hasFile(name));
  if (config) return config;
  if (/^\s*\[(?:workspace\.)?lints\.clippy\]/m.test(indexer.readText('Cargo.toml') ?? '')) {
    return '[lints.clippy] in Cargo.toml';
  }
  return null;
}

function detectRust(indexer: VirtualRepoIndexer, context: ProjectContext): void {
  if (!indexer.hasFile('Cargo.toml') && !indexer.hasFile('rust-toolchain.toml')) return;
  context.explain_log.push('Analyzing Rust ecosystem...');

  let rustVersion = 'stable';
  let versionSource = 'default';

  const rtToml = indexer.readText('rust-toolchain.toml');
  const rtPlain = indexer.readText('rust-toolchain');
  if (rtToml) {
    const m = rtToml.match(/channel\s*=\s*["']([^"']+)["']/);
    if (m) {
      rustVersion = m[1];
      versionSource = 'rust-toolchain.toml';
    }
  } else if (rtPlain && rtPlain.trim()) {
    rustVersion = rtPlain.trim();
    versionSource = 'rust-toolchain';
  }

  context.explain_log.push(`Detected Rust toolchain: ${rustVersion} (via ${versionSource})`);

  const cargo = indexer.readText('Cargo.toml') ?? '';
  let framework: string | null = null;
  if (cargo.includes('actix-web')) framework = 'Actix-Web';
  else if (cargo.includes('axum')) framework = 'Axum';
  else if (cargo.includes('rocket')) framework = 'Rocket';

  if (framework) {
    context.explain_log.push(`Detected Framework: ${framework}`);
  }

  const clippy = clippySource(indexer);
  context.explain_log.push(
    clippy
      ? `Detected Linter: clippy (via ${clippy})`
      : "Skipping clippy: the project doesn't run it in CI and has no clippy.toml or [lints.clippy], " +
          'so new lints in each Rust release would fail the job. Add one to enable it.'
  );

  context.languages.push({
    language: 'rust',
    runtime_version: rustVersion,
    version_source: versionSource,
    package_manager: 'cargo',
    install_cmd: 'cargo fetch',
    build_cmd: 'cargo build --release',
    test_cmd: 'cargo test --verbose',
    lint_cmd: clippy ? 'cargo clippy -- -D warnings' : null,
    working_dir: '.',
    framework,
    confidence: 0.98,
  });
}

const GOLANGCI_CONFIG_NAMES = ['.golangci.yml', '.golangci.yaml', '.golangci.toml', '.golangci.json'];

/**
 * `golangci-lint run` with a golangci-lint v2 config, otherwise null; mirrors
 * _detect_golangci_lint in detectors/go_detector.py. Without a config the default linters
 * usually fail an unprepared codebase, and a v1 config needs golangci-lint v1, which can't
 * type-check current Go.
 */
function detectGolangciLint(indexer: VirtualRepoIndexer, context: ProjectContext): string | null {
  const config = GOLANGCI_CONFIG_NAMES.find((name) => indexer.hasFile(name));
  if (!config) {
    context.explain_log.push('No golangci-lint config; skipping the lint step (add .golangci.yml to enable it)');
    return null;
  }
  const content = indexer.readText(config) ?? '';
  let isV2 = false;
  if (config.endsWith('.json')) {
    try {
      const data = JSON.parse(content) as unknown;
      isV2 = typeof data === 'object' && data !== null && String((data as { version?: unknown }).version ?? '').trim() === '2';
    } catch {
      isV2 = false;
    }
  } else {
    // A top-level `version = "2"` (TOML) or `version: "2"` (YAML).
    const sep = config.endsWith('.toml') ? '=' : ':';
    isV2 = new RegExp(`^version\\s*${sep}\\s*["']?2["']?\\s*(?:#.*)?$`, 'm').test(content);
  }
  if (isV2) {
    context.explain_log.push(`Detected Linter: golangci-lint v2 (via ${config})`);
    return 'golangci-lint run';
  }
  context.explain_log.push(
    `Skipping golangci-lint: ${config} uses the v1 config format, which current golangci-lint can't read. ` +
      "Run 'golangci-lint migrate' to convert it, then re-run hx generate."
  );
  return null;
}

function detectGo(indexer: VirtualRepoIndexer, context: ProjectContext): void {
  if (!indexer.hasFile('go.mod') && indexer.findBySuffix('.go').length === 0) return;
  context.explain_log.push('Analyzing Go ecosystem...');

  let goVersion = '1.22';
  let versionSource = 'default';
  const goMod = indexer.readText('go.mod') ?? '';

  if (goMod) {
    const m = goMod.match(/^go\s+([0-9]+(?:\.[0-9]+)?)/m);
    if (m) {
      goVersion = m[1];
      versionSource = 'go.mod';
    }
  }

  context.explain_log.push(`Detected Go version: ${goVersion} (via ${versionSource})`);

  let framework: string | null = null;
  if (goMod.includes('github.com/gin-gonic/gin')) framework = 'Gin';
  else if (goMod.includes('github.com/labstack/echo')) framework = 'Echo';
  else if (goMod.includes('github.com/gofiber/fiber')) framework = 'Fiber';

  if (framework) {
    context.explain_log.push(`Detected Framework: ${framework}`);
  }

  context.languages.push({
    language: 'go',
    runtime_version: goVersion,
    version_source: versionSource,
    package_manager: 'gomod',
    install_cmd: 'go mod download',
    build_cmd: 'go build -v ./...',
    test_cmd: 'go test -v -race ./...',
    lint_cmd: detectGolangciLint(indexer, context),
    working_dir: '.',
    framework,
    confidence: 0.95,
  });
}

function detectCpp(indexer: VirtualRepoIndexer, context: ProjectContext): void {
  const indicators = ['CMakeLists.txt', 'conanfile.txt', 'conanfile.py', 'vcpkg.json'];
  const hasCppSources = ['.cpp', '.cc', '.hpp', '.c', '.h'].some(
    (ext) => indexer.findBySuffix(ext).length > 0
  );
  // Sources alone (a C extension in a Python package, vendored code) have nothing to build with.
  if (!indicators.some((f) => indexer.hasFile(f)) && !(indexer.hasFile('Makefile') && hasCppSources)) {
    if (hasCppSources) {
      context.explain_log.push(
        'Found C/C++ source files but no CMakeLists.txt, Makefile, Conan or vcpkg manifest at the repository root; skipping the C/C++ job'
      );
    }
    return;
  }

  context.explain_log.push('Analyzing C / C++ ecosystem...');

  let packageManager = 'cmake';
  let installCmd = '';
  let buildCmd = 'cmake -B build -S . && cmake --build build';
  let testCmd = 'ctest --test-dir build --output-on-failure';
  let runtimeVersion = 'latest';
  let versionSource = 'system';

  if (indexer.hasFile('conanfile.txt') || indexer.hasFile('conanfile.py')) {
    packageManager = 'conan';
    installCmd = 'conan install . --output-folder=build --build=missing';
    context.explain_log.push('Detected Package Manager: Conan');
  } else if (indexer.hasFile('vcpkg.json')) {
    packageManager = 'vcpkg';
    installCmd = 'vcpkg install';
    context.explain_log.push('Detected Package Manager: vcpkg');
  } else if (indexer.hasFile('CMakeLists.txt')) {
    packageManager = 'cmake';
    installCmd = 'cmake -B build -S . -DCMAKE_EXPORT_COMPILE_COMMANDS=ON';
    buildCmd = 'cmake -B build -S . -DCMAKE_EXPORT_COMPILE_COMMANDS=ON && cmake --build build';
    context.explain_log.push('Detected Build Tool: CMake (via CMakeLists.txt)');
    const cmake = indexer.readText('CMakeLists.txt') ?? '';
    const stdMatch = cmake.match(/set\s*\(\s*CMAKE_CXX_STANDARD\s+(\d+)\s*\)/i);
    if (stdMatch) {
      runtimeVersion = `c++${stdMatch[1]}`;
      versionSource = 'CMakeLists.txt';
      context.explain_log.push(`Detected C++ Standard: ${runtimeVersion} (via CMakeLists.txt)`);
    }
  } else if (indexer.hasFile('Makefile')) {
    packageManager = 'make';
    buildCmd = 'make';
    testCmd = 'make test';
    context.explain_log.push('Detected Build Tool: Make (via Makefile)');
  }

  let lintCmd: string | null = null;
  if (indexer.hasFile('.clang-tidy')) {
    if (indexer.hasFile('CMakeLists.txt')) {
      // run-clang-tidy lints every file in build/compile_commands.json.
      lintCmd = 'run-clang-tidy -p build';
      const exportFlag = '-DCMAKE_EXPORT_COMPILE_COMMANDS=ON';
      if (!buildCmd.includes(exportFlag)) {
        buildCmd = buildCmd.replace('cmake -B build -S .', `cmake -B build -S . ${exportFlag}`);
      }
      context.explain_log.push('Detected Linter: clang-tidy (via .clang-tidy)');
    } else {
      context.explain_log.push(
        'Skipping clang-tidy: .clang-tidy found, but without CMakeLists.txt there is no compile_commands.json for it to read'
      );
    }
  }

  context.languages.push({
    language: 'cpp',
    runtime_version: runtimeVersion,
    version_source: versionSource,
    package_manager: packageManager,
    install_cmd: installCmd || "echo 'No package manager'",
    build_cmd: buildCmd,
    test_cmd: testCmd,
    lint_cmd: lintCmd,
    working_dir: '.',
    framework: null,
    confidence: 0.9,
  });
}

function detectDocker(indexer: VirtualRepoIndexer, context: ProjectContext): void {
  const composeFiles = ['docker-compose.yml', 'docker-compose.yaml', 'compose.yml', 'compose.yaml'].filter((f) =>
    indexer.hasFile(f)
  );
  const hasDocker = indexer.hasFile('Dockerfile') || composeFiles.length > 0;
  if (!hasDocker) return;

  context.explain_log.push('Analyzing Docker configurations...');

  const df = indexer.readText('Dockerfile');
  if (df) {
    const exposedPorts: number[] = [];
    let baseImage = '';
    let buildTarget: string | null = null;
    let user: string | null = null;
    const hasHealthcheck = /^\s*HEALTHCHECK/m.test(df);

    for (const rawLine of df.split('\n')) {
      const line = rawLine.trim();
      if (line.toUpperCase().startsWith('FROM ')) {
        const parts = line.split(/\s+/);
        user = null; // each stage starts as its base image's user
        if (parts.length >= 2) {
          baseImage = parts[1];
          const upper = parts.map((p) => p.toUpperCase());
          const asIdx = upper.indexOf('AS');
          buildTarget = asIdx !== -1 && asIdx + 1 < parts.length ? parts[asIdx + 1] : null;
        }
      } else if (line.toUpperCase().startsWith('USER ')) {
        user = line.slice(5).trim() || null;
      } else if (line.toUpperCase().startsWith('EXPOSE ')) {
        const portTokens = line.replace(/^EXPOSE\s+/i, '').split(/\s+/);
        for (const p of portTokens) {
          const clean = p.split('/')[0];
          if (/^\d+$/.test(clean)) {
            exposedPorts.push(Number(clean));
          }
        }
      }
    }

    const container: ContainerContext = {
      dockerfile_path: 'Dockerfile',
      exposed_ports: exposedPorts,
      base_image: baseImage,
      has_healthcheck: hasHealthcheck,
      build_target: buildTarget,
      user,
    };
    context.containers.push(container);
    context.explain_log.push(
      `Parsed Dockerfile 'Dockerfile': base=${baseImage}, exposed=[${exposedPorts.join(', ')}], healthcheck=${hasHealthcheck}, build_target=${buildTarget ?? 'none'}`
    );
  }

  for (const cf of composeFiles) {
    const content = indexer.readText(cf) ?? '';
    if (content.includes('postgres')) {
      const imgMatch = content.match(/image:\s*["']?(postgres[^\s"']+)/);
      addServiceIfMissing(
        context,
        {
          name: 'postgres',
          image: imgMatch ? imgMatch[1] : 'postgres:16-alpine',
          ports: [5432],
          env: {
            POSTGRES_USER: 'test_user',
            POSTGRES_PASSWORD: 'test_password',
            POSTGRES_DB: 'test_db',
          },
          source_file: cf,
        },
        `Detected Backing Service: postgres (via ${cf})`
      );
    }
    if (content.includes('redis')) {
      const imgMatch = content.match(/image:\s*["']?(redis[^\s"']+)/);
      addServiceIfMissing(
        context,
        {
          name: 'redis',
          image: imgMatch ? imgMatch[1] : 'redis:7-alpine',
          ports: [6379],
          env: {},
          source_file: cf,
        },
        `Detected Backing Service: redis (via ${cf})`
      );
    }
    if (content.includes('mongo')) {
      const imgMatch = content.match(/image:\s*["']?(mongo[^\s"']+)/);
      addServiceIfMissing(
        context,
        {
          name: 'mongodb',
          image: imgMatch ? imgMatch[1] : 'mongo:7',
          ports: [27017],
          env: {},
          source_file: cf,
        },
        `Detected Backing Service: mongodb (via ${cf})`
      );
    }
  }
}

function detectEnv(indexer: VirtualRepoIndexer, context: ProjectContext): void {
  const candidates = ['.env.example', '.env.template', '.env.sample', '.env.dist', '.env.local.example'];
  const envFiles = candidates.filter((f) => indexer.hasFile(f));
  if (envFiles.length === 0) return;

  context.explain_log.push('Analyzing environment templates and secret definitions...');
  const foundSecrets = new Set<string>();

  for (const ef of envFiles) {
    const content = indexer.readText(ef) ?? '';
    for (const rawLine of content.split('\n')) {
      const line = rawLine.trim();
      if (!line || line.startsWith('#') || !line.includes('=')) continue;
      const eqIdx = line.indexOf('=');
      const key = line.slice(0, eqIdx).trim();
      const val = line.slice(eqIdx + 1).trim().replace(/^['"]|['"]$/g, '');
      const isSensitive = SENSITIVE_KEYWORDS.some((kw) => key.toUpperCase().includes(kw));
      if (isSensitive) {
        foundSecrets.add(key);
      } else if (/^(?:your[-_]|change[-_]?me$|x{3,}$)|\[[a-z][\w-]*\]|<[a-z][\w-]*>/i.test(val)) {
        context.explain_log.push("Skipped placeholder for " + key + " in " + ef);
      } else {
        context.env_vars[key] = val;
      }
    }
    context.explain_log.push(
      `Scanned ${ef}: discovered ${Object.keys(context.env_vars).length} env defaults and ${foundSecrets.size} potential secrets`
    );
  }

  for (const s of Array.from(foundSecrets).sort()) {
    addSecretIfMissing(context, s);
    context.explain_log.push(`Wired sensitive secret: ${s} -> \${{ secrets.${s} }}`);
  }
}

function detectCloud(indexer: VirtualRepoIndexer, context: ProjectContext): void {
  const hasVercel = indexer.hasFile('vercel.json') || indexer.hasFile('.vercel');
  const hasFirebase = indexer.hasFile('firebase.json') || indexer.hasFile('.firebaserc');
  if (!hasVercel && !hasFirebase) return;

  context.explain_log.push('Analyzing cloud deployment targets...');

  if (hasVercel) {
    let vercelCfg: Record<string, unknown> = {};
    const raw = indexer.readText('vercel.json');
    if (raw) {
      try {
        vercelCfg = JSON.parse(raw) as Record<string, unknown>;
      } catch {
        vercelCfg = {};
      }
    }
    const projectName = (vercelCfg.name as string | undefined) ?? context.repo_name;
    const framework = (vercelCfg.framework as string | undefined) ?? 'auto';
    const features = ['hosting'];
    if (vercelCfg.functions || indexer.files.some((f) => f.startsWith('api/'))) {
      features.push('serverless');
    }
    const secrets = ['VERCEL_TOKEN', 'VERCEL_ORG_ID', 'VERCEL_PROJECT_ID'];
    secrets.forEach((s) => addSecretIfMissing(context, s));

    const target: DeploymentTarget = {
      platform: 'vercel',
      config_file: indexer.hasFile('vercel.json') ? 'vercel.json' : '.vercel',
      project_id: projectName,
      features,
      deploy_cmd: 'vercel --prod',
      preview_deploy_cmd: 'vercel',
      required_secrets: secrets,
    };
    context.deployment_targets.push(target);
    context.explain_log.push(
      `Detected Vercel target (project: '${projectName}', framework: ${framework}, features: [${features.join(', ')}])`
    );
  }

  if (hasFirebase) {
    let fbCfg: Record<string, unknown> = {};
    const rawFb = indexer.readText('firebase.json');
    if (rawFb) {
      try {
        fbCfg = JSON.parse(rawFb) as Record<string, unknown>;
      } catch {
        fbCfg = {};
      }
    }
    let projectId: string | null = null;
    const rawRc = indexer.readText('.firebaserc');
    if (rawRc) {
      try {
        const rcData = JSON.parse(rawRc) as { projects?: { default?: string } };
        projectId = rcData.projects?.default ?? null;
      } catch {
        projectId = null;
      }
    }
    projectId = projectId ?? context.repo_name;

    const features: string[] = [];
    for (const feat of ['hosting', 'functions', 'firestore', 'storage', 'emulators', 'remoteconfig']) {
      if (feat in fbCfg) features.push(feat);
    }
    if (features.length === 0) features.push('hosting');

    const secrets = ['FIREBASE_SERVICE_ACCOUNT'];
    secrets.forEach((s) => addSecretIfMissing(context, s));

    const target: DeploymentTarget = {
      platform: 'firebase',
      config_file: indexer.hasFile('firebase.json') ? 'firebase.json' : '.firebaserc',
      project_id: projectId,
      features,
      deploy_cmd: features.length === 1 && features[0] === 'hosting' ? 'firebase deploy --only hosting' : 'firebase deploy',
      preview_deploy_cmd: 'firebase hosting:channel:deploy preview',
      required_secrets: secrets,
    };
    context.deployment_targets.push(target);
    context.explain_log.push(
      `Detected Firebase target (project: '${projectId}', features: [${features.join(', ')}])`
    );
  }
}

function resolvePathFilters(policy: HeurixPolicy): { paths: string[] | null; pathsIgnore: string[] | null } {
  // The playground generates one root job, which tests the whole tree, so there is no inferred
  // filter (hx generate filters only per-package jobs, and never with a no-op `**`).
  let paths: string[] | null = null;
  let pathsIgnore: string[] | null = null;
  // Explicit [ci].paths / [ci].paths_ignore policy wins.
  if (policy.paths !== null) paths = policy.paths.length > 0 ? [...policy.paths] : null;
  if (policy.pathsIgnore.length > 0) {
    if (paths) {
      // GitHub rejects `paths` + `paths-ignore` on one event: fold ignores in as negations.
      paths = [...paths, ...policy.pathsIgnore.map((p) => `!${p}`)];
    } else {
      pathsIgnore = [...policy.pathsIgnore];
    }
  }
  return { paths, pathsIgnore };
}

/** Checkout without leaving the job token in .git/config, as hx generates it. */
const CHECKOUT_STEP = [
  '      - name: Checkout repository',
  uses('actions/checkout'),
  '        with:',
  '          persist-credentials: false',
];

function synthesizeGitHubActions(context: ProjectContext, policy: HeurixPolicy): string {
  const { paths, pathsIgnore } = resolvePathFilters(policy);
  const filterLines: string[] = [];
  if (paths) filterLines.push('    paths:', ...paths.map((p) => `      - ${yamlScalar(p)}`));
  if (pathsIgnore) filterLines.push('    paths-ignore:', ...pathsIgnore.map((p) => `      - ${yamlScalar(p)}`));

  const lines: string[] = [
    '# Synthesized deterministically by Heurix (hx)',
    '# Non-destructive updates: preserve blocks marked with # @heurix:preserve',
    'name: CI',
    'permissions:',
    '  contents: read',
    'concurrency:',
    '  group: ${{ github.workflow }}-${{ github.ref }}',
    "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}",
    'on:',
    '  push:',
    '    branches:',
    '      - main',
    '      - master',
    ...filterLines,
    '  pull_request:',
    '    branches:',
    '      - main',
    '      - master',
    ...filterLines,
  ];

  const timeout = `    timeout-minutes: ${policy.timeoutMinutes}`;
  lines.push('jobs:', '  test:', `    runs-on: ${context.runner}`, timeout);

  if (context.services.length > 0) {
    lines.push('    services:');
    for (const svc of context.services) {
      lines.push(`      ${svc.name.toLowerCase()}:`);
      lines.push(`        image: ${svc.image}`);
      if (Object.keys(svc.env).length > 0) {
        lines.push('        env:');
        for (const [k, v] of Object.entries(svc.env)) {
          lines.push(`          ${k}: ${v}`);
        }
      }
      if (svc.ports.length > 0) {
        lines.push('        ports:');
        for (const p of svc.ports) {
          lines.push(`          - ${p}:${p}`);
        }
      }
      if (svc.name.toLowerCase().includes('postgres')) {
        lines.push(
          '        options: --health-cmd pg_isready --health-interval 10s --health-timeout 5s --health-retries 5'
        );
      } else if (svc.name.toLowerCase().includes('redis')) {
        lines.push(
          '        options: --health-cmd "redis-cli ping" --health-interval 10s --health-timeout 5s --health-retries 5'
        );
      }
    }
  }

  lines.push('    steps:', ...CHECKOUT_STEP);

  for (const lang of context.languages) {
    if (lang.language === 'python') {
      if (lang.package_manager === 'uv') {
        lines.push(
          // setup-uv's python-version sets UV_PYTHON and uv installs that Python itself.
          '      - name: Install uv',
          uses('astral-sh/setup-uv'),
          '        with:',
          '          enable-cache: true',
          `          python-version: '${lang.runtime_version}'`,
          '      - name: Install dependencies',
          `        run: ${lang.install_cmd}`
        );
      } else if (lang.package_manager === 'poetry') {
        lines.push(
          `      - name: Set up Python ${lang.runtime_version}`,
          uses('actions/setup-python'),
          '        with:',
          `          python-version: '${lang.runtime_version}'`,
          '          cache: poetry',
          '      - name: Install Poetry',
          uses('snok/install-poetry'),
          '        with:',
          '          virtualenvs-create: true',
          '          virtualenvs-in-project: true',
          '      - name: Install dependencies',
          `        run: ${lang.install_cmd}`
        );
      } else {
        lines.push(
          `      - name: Set up Python ${lang.runtime_version}`,
          uses('actions/setup-python'),
          '        with:',
          `          python-version: '${lang.runtime_version}'`
        );
        // Without a dependency file to key on, setup-python's pip cache looks for requirements.txt and fails.
        if (lang.cache_dependency_path) {
          const cache = lang.package_manager === 'pipenv' ? 'pipenv' : 'pip';
          lines.push(`          cache: ${cache}`, `          cache-dependency-path: ${lang.cache_dependency_path}`);
        }
        lines.push('      - name: Install dependencies', `        run: ${lang.install_cmd}`);
      }
    } else if (lang.language === 'node') {
      if (lang.package_manager === 'pnpm') {
        lines.push(
          '      - name: Install pnpm',
          uses('pnpm/action-setup'),
          '        with:',
          "          version: '9'",
          `      - name: Set up Node.js ${lang.runtime_version}`,
          uses('actions/setup-node'),
          '        with:',
          `          node-version: ${lang.runtime_version}`,
          // setup-node fails the job when caching is on and no lockfile exists.
          ...(lang.cache_dependency_path ? ['          cache: pnpm'] : [])
        );
      } else if (lang.package_manager === 'bun') {
        lines.push(
          '      - name: Set up Bun',
          uses('oven-sh/setup-bun'),
          '        with:',
          '          bun-version: latest'
        );
      } else {
        lines.push(
          `      - name: Set up Node.js ${lang.runtime_version}`,
          uses('actions/setup-node'),
          '        with:',
          `          node-version: ${lang.runtime_version}`,
          ...(lang.cache_dependency_path
            ? [`          cache: ${lang.package_manager === 'yarn' ? 'yarn' : 'npm'}`]
            : [])
        );
      }
      lines.push('      - name: Install dependencies', `        run: ${lang.install_cmd}`);
    } else if (lang.language === 'rust') {
      lines.push(
        `      - name: Set up Rust (${lang.runtime_version})`,
        '        uses: dtolnay/rust-toolchain@stable',
        '        with:',
        `          toolchain: ${lang.runtime_version}`,
        '      - name: Rust Cache',
        uses('Swatinem/rust-cache')
      );
    } else if (lang.language === 'go') {
      lines.push(
        `      - name: Set up Go ${lang.runtime_version}`,
        uses('actions/setup-go'),
        '        with:',
        `          go-version: '${lang.runtime_version}'`,
        '          cache: true',
        '      - name: Download Go dependencies',
        `        run: ${lang.install_cmd}`
      );
    } else if (lang.language === 'cpp') {
      const aptPkgs = lang.lint_cmd?.includes('clang-tidy')
        ? 'cmake ninja-build build-essential clang-tidy'
        : 'cmake ninja-build build-essential';
      lines.push(
        `      - name: Install build tools (${lang.runtime_version})`,
        `        run: sudo apt-get update && sudo apt-get install -y ${aptPkgs}`
      );
    }

    // The build step gets the test env too: `next build` and Vite read the same variables.
    const stepEnv: string[] = [];
    const envEntries = Object.entries(context.env_vars);
    const testSecrets = context.required_secrets.filter((s) => !isDeploymentSecret(s));
    if (envEntries.length > 0 || testSecrets.length > 0) {
      stepEnv.push('        env:');
      for (const [k, v] of envEntries) {
        stepEnv.push(`          ${k}: ${v}`);
      }
      for (const s of testSecrets) {
        stepEnv.push(`          ${s}: \${{ secrets.${s} }}`);
      }
    }

    if (lang.language === 'cpp') {
      if (lang.build_cmd) {
        lines.push(`      - name: Build (${lang.language})`, `        run: ${lang.build_cmd}`, ...stepEnv);
      }
      if (lang.lint_cmd) {
        lines.push(`      - name: Lint code (${lang.language})`, `        run: ${lang.lint_cmd}`);
      }
    } else if (lang.language === 'go') {
      // The detector only sets lint_cmd for a golangci-lint v2 config.
      if (lang.lint_cmd) {
        lines.push(
          '      - name: Run golangci-lint',
          uses('golangci/golangci-lint-action'),
          '        with:',
          '          version: latest'
        );
      }
      if (lang.build_cmd) {
        lines.push(`      - name: Build (${lang.language})`, `        run: ${lang.build_cmd}`, ...stepEnv);
      }
    } else {
      if (lang.lint_cmd) {
        lines.push(`      - name: Lint code (${lang.language})`, `        run: ${lang.lint_cmd}`);
      }
      if (lang.build_cmd) {
        lines.push(`      - name: Build (${lang.language})`, `        run: ${lang.build_cmd}`, ...stepEnv);
      }
    }

    if (lang.test_cmd) {
      lines.push(`      - name: Run tests (${lang.language})`, `        run: ${lang.test_cmd}`, ...stepEnv);
    }
  }

  for (const target of context.deployment_targets) {
    if (target.platform === 'vercel') {
      lines.push(
        '  deploy_vercel:',
        '    name: Deploy to Vercel',
        '    needs: test',
        '    runs-on: ubuntu-latest',
        "    if: github.ref == 'refs/heads/main' && github.event_name == 'push'",
        timeout,
        '    steps:',
        ...CHECKOUT_STEP,
        '      - name: Deploy to Vercel (Production)',
        uses('amondnet/vercel-action'),
        '        with:',
        '          vercel-token: ${{ secrets.VERCEL_TOKEN }}',
        '          vercel-org-id: ${{ secrets.VERCEL_ORG_ID }}',
        '          vercel-project-id: ${{ secrets.VERCEL_PROJECT_ID }}',
        '          vercel-args: --prod'
      );
    } else if (target.platform === 'firebase') {
      lines.push(
        '  deploy_firebase:',
        '    name: Deploy to Firebase',
        '    needs: test',
        '    runs-on: ubuntu-latest',
        "    if: github.ref == 'refs/heads/main' && github.event_name == 'push'",
        timeout,
        '    steps:',
        ...CHECKOUT_STEP,
        '      - name: Deploy to Firebase Hosting',
        uses('FirebaseExtended/action-hosting-deploy'),
        '        with:',
        '          repoToken: ${{ secrets.GITHUB_TOKEN }}',
        '          firebaseServiceAccount: ${{ secrets.FIREBASE_SERVICE_ACCOUNT }}',
        `          projectId: ${target.project_id ?? context.repo_name}`,
        '          channelId: live'
      );
    }
  }

  return lines.join('\n') + '\n';
}

function synthesizeDependabot(context: ProjectContext): string {
  const lines = [
    '# Synthesized deterministically by Heurix (hx)',
    'version: 2',
    'updates:',
    '  - package-ecosystem: github-actions',
    '    directory: /',
    '    schedule:',
    '      interval: weekly',
    '    open-pull-requests-limit: 10',
  ];

  const seenEcosystems = new Set<string>();
  for (const lang of context.languages) {
    const eco =
      lang.language === 'python'
        ? 'pip'
        : lang.language === 'node'
          ? 'npm'
          : lang.language === 'rust'
            ? 'cargo'
            : lang.language === 'go'
              ? 'gomod'
              : null;

    if (eco && !seenEcosystems.has(eco)) {
      seenEcosystems.add(eco);
      lines.push(
        `  - package-ecosystem: ${eco}`,
        '    directory: /',
        '    schedule:',
        '      interval: weekly',
        '    open-pull-requests-limit: 10'
      );
    }

    if (lang.language === 'node') {
      for (const pkg of context.monorepo_packages) {
        lines.push(
          '  - package-ecosystem: npm',
          `    directory: /${pkg.path}`,
          '    schedule:',
          '      interval: weekly',
          '    open-pull-requests-limit: 5'
        );
      }
    }
  }

  if (context.containers.length > 0) {
    lines.push(
      '  - package-ecosystem: docker',
      '    directory: /',
      '    schedule:',
      '      interval: weekly',
      '    open-pull-requests-limit: 10'
    );
  }

  return lines.join('\n') + '\n';
}

function synthesizeKubernetes(context: ProjectContext, policy: HeurixPolicy): Record<string, string> {
  // Manifests only for containerized repos (or an explicit include_k8s = true policy):
  // a framework alone no longer produces a Deployment for an image nothing builds.
  if (policy.includeK8s === false) return {};
  if (context.containers.length === 0 && policy.includeK8s !== true) return {};
  // A Dockerfile alone isn't a request for Kubernetes (mirrors _k8s_skip_reason).
  if (!policy.asksForK8s) return {};

  const appName = context.repo_name.toLowerCase().replace(/_/g, '-');
  const primary = context.languages[0];
  const isStreamlit = primary?.framework === 'Streamlit';

  let port = 8080;
  if (isStreamlit) port = 8501;
  else if (context.containers[0]?.exposed_ports.length) port = context.containers[0].exposed_ports[0];
  else if (primary?.framework === 'FastAPI') port = 8000;
  else if (primary?.framework === 'Next.js' || primary?.framework === 'Express') port = 3000;

  const isSystems = primary?.language === 'go' || primary?.language === 'rust';
  const cpuReq = isSystems ? '50m' : '100m';
  const memReq = isSystems ? '64Mi' : '256Mi';
  const memLimit = isSystems ? '256Mi' : '512Mi';

  // Deploy credentials (VERCEL_*, FIREBASE_*, ...) never reach the app pod.
  const podSecrets = context.required_secrets.filter((s) => !isDeploymentSecret(s));
  const imageTag = policy.imageTag ?? 'latest';

  const envFromLines: string[] = [];
  if (Object.keys(context.env_vars).length > 0 || podSecrets.length > 0) {
    envFromLines.push('          envFrom:');
    if (Object.keys(context.env_vars).length > 0) {
      envFromLines.push(`            - configMapRef:\n                name: ${appName}-config`);
    }
    if (podSecrets.length > 0) {
      envFromLines.push(
        `            - secretRef:\n                name: ${appName}-secrets\n                optional: true`
      );
    }
  }

  const HTTP_PROBE_PATHS: Record<string, string> = {
    Streamlit: '/_stcore/health',
    FastAPI: '/health',
    'Next.js': '/',
  };
  const probePath = primary?.framework ? HTTP_PROBE_PATHS[primary.framework] : undefined;
  const probe = (name: string, delay: number) =>
    probePath
      ? `          ${name}:\n            httpGet:\n              path: ${probePath}\n              port: ${port}\n            initialDelaySeconds: ${delay}\n            periodSeconds: 10`
      : `          ${name}:\n            tcpSocket:\n              port: ${port}\n            initialDelaySeconds: ${delay}\n            periodSeconds: 10`;

  // Mirrors kubernetes._image_uid: runAsNonRoot only with a UID the kubelet can check.
  const KNOWN_USER_UIDS: Record<string, number> = { node: 1000, nobody: 65534, nonroot: 65532, 'www-data': 33, nginx: 101 };
  const container = context.containers.find((c) => c.exposed_ports.length) ?? context.containers[0];
  let runAsUser: number | null = null;
  if (container?.user) {
    const name = container.user.split(':')[0].trim();
    runAsUser = /^\d+$/.test(name) ? Number(name) || null : (KNOWN_USER_UIDS[name] ?? null);
  } else if (container && /:[^/]*nonroot[^/]*$/.test(container.base_image)) {
    runAsUser = 65532;
  }
  const podSecurity = [
    '      securityContext:',
    ...(runAsUser ? ['        runAsNonRoot: true', `        runAsUser: ${runAsUser}`] : []),
    '        seccompProfile:',
    '          type: RuntimeDefault',
    ...(port < 1024
      ? ['        sysctls:', '          - name: net.ipv4.ip_unprivileged_port_start', "            value: '0'"]
      : []),
  ];
  const writable = ['/tmp', ...(/^nginx/.test((container?.base_image ?? '').toLowerCase().split('/').pop() ?? '') ? ['/var/cache/nginx', '/var/run'] : [])];
  const volumeName = (path: string) => path.replace(/^\/+|\/+$/g, '').replace(/\//g, '-');

  const deployment = [
    '# Synthesized deterministically by Heurix (hx)',
    'apiVersion: apps/v1',
    'kind: Deployment',
    'metadata:',
    `  name: ${appName}`,
    '  labels:',
    `    app: ${appName}`,
    'spec:',
    '  replicas: 2',
    '  selector:',
    '    matchLabels:',
    `      app: ${appName}`,
    '  template:',
    '    metadata:',
    '      labels:',
    `        app: ${appName}`,
    '    spec:',
    ...podSecurity,
    '      containers:',
    `        - name: ${appName}`,
    `          image: ${appName}:${imageTag}`,
    '          securityContext:',
    '            allowPrivilegeEscalation: false',
    '            readOnlyRootFilesystem: true',
    '            capabilities:',
    '              drop:',
    '                - ALL',
    '          ports:',
    `            - containerPort: ${port}`,
    '          resources:',
    '            requests:',
    `              cpu: ${cpuReq}`,
    `              memory: ${memReq}`,
    '            limits:',
    '              cpu: 500m',
    `              memory: ${memLimit}`,
    probe('livenessProbe', 15),
    probe('readinessProbe', 5),
    ...envFromLines,
    '          volumeMounts:',
    ...writable.flatMap((path) => [`            - name: ${volumeName(path)}`, `              mountPath: ${path}`]),
    '      volumes:',
    ...writable.flatMap((path) => [`        - name: ${volumeName(path)}`, '          emptyDir: {}']),
    '',
  ].join('\n');

  const service = [
    '# Synthesized deterministically by Heurix (hx)',
    'apiVersion: v1',
    'kind: Service',
    'metadata:',
    `  name: ${appName}-service`,
    '  labels:',
    `    app: ${appName}`,
    'spec:',
    '  type: ClusterIP',
    '  selector:',
    `    app: ${appName}`,
    '  ports:',
    '    - protocol: TCP',
    '      port: 80',
    `      targetPort: ${port}`,
    '',
  ].join('\n');

  const ingress = [
    '# Synthesized deterministically by Heurix (hx)',
    'apiVersion: networking.k8s.io/v1',
    'kind: Ingress',
    'metadata:',
    `  name: ${appName}-ingress`,
    'spec:',
    '  ingressClassName: nginx',
    '  rules:',
    '    - http:',
    '        paths:',
    '          - path: /',
    '            pathType: Prefix',
    '            backend:',
    '              service:',
    `                name: ${appName}-service`,
    '                port:',
    '                  number: 80',
    '',
  ].join('\n');

  const kindConfig = [
    '# Synthesized deterministically by Heurix (hx)',
    'kind: Cluster',
    'apiVersion: kind.x-k8s.io/v1alpha4',
    'metadata:',
    `  name: ${appName}-cluster`,
    'nodes:',
    '  - role: control-plane',
    '    kubeadmConfigPatches:',
    '      - |',
    '        kind: InitConfiguration',
    '        nodeRegistration:',
    '          kubeletExtraArgs:',
    '            node-labels: "ingress-ready=true"',
    '    extraPortMappings:',
    '      - containerPort: 80',
    '        hostPort: 80',
    '        protocol: TCP',
    '      - containerPort: 443',
    '        hostPort: 443',
    '        protocol: TCP',
    '',
  ].join('\n');

  const k8sOutputs: Record<string, string> = {
    'k8s/deployment.yaml': deployment,
    'k8s/service.yaml': service,
    'k8s/ingress.yaml': ingress,
    'k8s/kind-config.yaml': kindConfig,
  };

  if (Object.keys(context.env_vars).length > 0) {
    const cmLines = [
      '# Synthesized deterministically by Heurix (hx)',
      'apiVersion: v1',
      'kind: ConfigMap',
      'metadata:',
      `  name: ${appName}-config`,
      '  labels:',
      `    app: ${appName}`,
      'data:',
      ...Object.entries(context.env_vars).map(([k, v]) => `  ${k}: ${JSON.stringify(v)}`),
      '',
    ];
    k8sOutputs['k8s/configmap.yaml'] = cmLines.join('\n');
  }

  if (podSecrets.length > 0) {
    k8sOutputs['k8s/secret.yaml'] = [
      '# Synthesized deterministically by Heurix (hx)',
      'apiVersion: v1',
      'kind: Secret',
      'metadata:',
      `  name: ${appName}-secrets`,
      '  labels:',
      `    app: ${appName}`,
      'type: Opaque',
      'stringData:',
      ...[...podSecrets].sort().map((k) => `  ${k}: CHANGE_ME`),
      '',
    ].join('\n');
  }

  return k8sOutputs;
}

/**
 * The Prettier config (or package.json) that makes Prettier prefer double quotes in YAML, or null
 * when the repository doesn't use Prettier, sets `singleQuote: true`, or the config can't be read;
 * mirrors core/yamlstyle.py (without `overrides`). Prettier would otherwise rewrite the generated
 * `'3.12'` as `"3.12"`, failing a `prettier --check .` step.
 */
function prettierDoubleQuotes(indexer: VirtualRepoIndexer): string | null {
  const configs = [
    '.prettierrc',
    '.prettierrc.json',
    '.prettierrc.yaml',
    '.prettierrc.yml',
    '.prettierrc.toml',
    ...['.prettierrc', 'prettier.config'].flatMap((stem) =>
      ['js', 'cjs', 'mjs', 'ts', 'cts', 'mts'].map((ext) => `${stem}.${ext}`)
    ),
  ];
  for (const path of configs) {
    if (!indexer.hasFile(path)) continue;
    const text = indexer.readText(path) ?? '';
    const values = [...text.matchAll(/\b"?singleQuote"?\s*[:=]\s*(true|false)\b/g)].map((m) => m[1]);
    if (values.includes('true')) return null;
    const isCode = /\.(?:[cm]?[jt]s)$/.test(path);
    return isCode && values.length === 0 ? null : path;
  }
  let pkg: Record<string, unknown> = {};
  try {
    pkg = JSON.parse(indexer.readText('package.json') ?? '{}') as Record<string, unknown>;
  } catch {
    return null;
  }
  if ('prettier' in pkg) {
    const config = pkg.prettier;
    if (typeof config !== 'object' || config === null) return null;
    return (config as { singleQuote?: unknown }).singleQuote === true ? null : 'package.json';
  }
  const deps = {
    ...((pkg.dependencies as Record<string, string>) ?? {}),
    ...((pkg.devDependencies as Record<string, string>) ?? {}),
  };
  return 'prettier' in deps ? 'package.json' : null;
}

/** Single-quoted YAML scalars as Prettier rewrites them when it prefers double quotes. */
function preferDoubleQuotes(text: string): string {
  const blockHeader = /^(\s*)(?:-\s+)*(?:[^#'"\s][^#]*?:\s+|-\s*)?[|>][-+0-9]*\s*(?:#.*)?$/;
  const quotedValue = /^(\s*(?:-\s+)*(?:[^\s#'"[{][^#'"]*?:\s+)?)'([^'"\\]*)'(\s*(?:\s#.*)?)$/;
  const quotedKey = /^(\s*(?:-\s+)*)'([^'"\\:]*)'(:(?:\s.*)?)$/;
  const flowValue = /^(\s*(?:-\s+)*(?:[^\s#'"[{][^#'"]*?:\s+)?)(\[[^\]#]*\])(\s*(?:\s#.*)?)$/;
  let blockIndent: number | null = null;
  return text
    .split('\n')
    .map((line) => {
      const indent = line.length - line.trimStart().length;
      if (blockIndent !== null) {
        if (!line.trim() || indent > blockIndent) return line;
        blockIndent = null;
      }
      if (line.trimStart().startsWith('#')) return line;
      if (blockHeader.test(line)) {
        blockIndent = indent;
        return line;
      }
      let out = line.replace(quotedKey, '$1"$2"$3');
      if (quotedValue.test(out)) return out.replace(quotedValue, '$1"$2"$3');
      const flow = flowValue.exec(out);
      if (flow) {
        const items = flow[2].replace(/(?<=[[,])(\s*)'([^'"\\]*)'(?=\s*[,\]])/g, '$1"$2"');
        out = `${flow[1]}${items}${flow[3]}`;
      }
      return out;
    })
    .join('\n');
}

export function runHeurixScan(repoName: string, files: VirtualFile[]): ScanResult {
  const start = performance.now();
  const indexer = new VirtualRepoIndexer(files);
  const policy = loadPolicy(indexer);

  const context: ProjectContext = {
    repo_name: repoName,
    repo_root: `/workspace/${repoName}`,
    is_monorepo: false,
    monorepo_packages: [],
    languages: [],
    services: [],
    containers: [],
    deployment_targets: [],
    required_secrets: [],
    env_vars: {},
    explain_log: [`Scanning repository at /workspace/${repoName} (indexed ${indexer.files.length} files)...`],
    confidence: 1.0,
    runner: policy.runner ?? 'ubuntu-latest',
  };

  if (policy.error) {
    context.explain_log.push(`Warning: Invalid Policy: .heurix.toml could not be parsed (${policy.error}); using defaults`);
  } else if (policy.source) {
    const notes: string[] = [];
    if (policy.runner) notes.push(`runner=${policy.runner}`);
    if (policy.paths) notes.push(`paths=[${policy.paths.join(', ')}]`);
    if (policy.pathsIgnore.length) notes.push(`paths_ignore=[${policy.pathsIgnore.join(', ')}]`);
    if (policy.includeK8s !== null) notes.push(`include_k8s=${policy.includeK8s}`);
    if (!policy.includeDependabot) notes.push('include_dependabot=false');
    for (const [k, v] of Object.entries(policy.overrides)) notes.push(`${k}=${v}`);
    context.explain_log.push(`Loaded policy .heurix.toml${notes.length ? ` (${notes.join(', ')})` : ''}`);
  }

  detectPython(indexer, context);
  detectNode(indexer, context);
  detectRust(indexer, context);
  detectGo(indexer, context);
  detectCpp(indexer, context);
  detectDocker(indexer, context);
  detectEnv(indexer, context);
  detectCloud(indexer, context);

  // [overrides] pin runtimes explicitly (python = "3.12", node = "20.x", ...)
  for (const lang of context.languages) {
    const pinned = policy.overrides[lang.language];
    if (pinned && pinned !== lang.runtime_version) {
      lang.runtime_version = pinned;
      lang.version_source = '.heurix.toml [overrides]';
      context.explain_log.push(`Policy override: ${lang.language} runtime pinned to ${pinned}`);
    }
  }

  if (context.containers.length === 0 && policy.includeK8s !== true && context.languages.length > 0) {
    context.explain_log.push('Skipping Kubernetes manifests: no Dockerfile (repo is not containerized)');
  } else if (context.containers.length > 0 && policy.includeK8s !== false && !policy.asksForK8s) {
    context.explain_log.push(
      'Skipping Kubernetes manifests: nothing in the repository asks for them. Add a [kubernetes] section or include_k8s = true under [ci] in .heurix.toml',
    );
  }

  const synthesized: Record<string, string> = {};
  if (context.languages.length > 0 || context.deployment_targets.length > 0) {
    synthesized['.github/workflows/ci.yml'] = synthesizeGitHubActions(context, policy);
    if (policy.includeDependabot) {
      synthesized['.github/dependabot.yml'] = synthesizeDependabot(context);
    }
  }

  Object.assign(synthesized, synthesizeKubernetes(context, policy));

  const prettierConfig = prettierDoubleQuotes(indexer);
  if (prettierConfig) {
    context.explain_log.push(`Prettier prefers double quotes here (${prettierConfig}), so generated YAML uses them`);
    for (const path of Object.keys(synthesized)) synthesized[path] = preferDoubleQuotes(synthesized[path]);
  }

  const durationMs = Math.max(0.2, Number((performance.now() - start).toFixed(2)));
  return { context, policy, synthesized, durationMs };
}

export interface MergeSimulation {
  merged: string;
  /** Human-readable notes for hand-edited values the merge replaces (as `hx generate` prints). */
  replaced: string[];
  /** Keys kept because their line ends with `# @heurix:preserve`. */
  keptKeys: string[];
  /** Hand-written jobs whose ID Heurix generates, kept as they are (Heurix's job becomes heurix-<id>). */
  keptJobs: string[];
}

const HEURIX_HEADER_RE = /synthesized deterministically by heurix/i;

/** The lines of job `id` (its key line through its last line), or null. */
function jobBlock(lines: string[], id: string): { start: number; end: number } | null {
  const start = lines.findIndex((l) => l === `  ${id}:` || l.startsWith(`  ${id}: `));
  if (start === -1) return null;
  let end = start + 1;
  while (end < lines.length && !/^  [a-zA-Z0-9_-]+:/.test(lines[end]) && !/^\S/.test(lines[end])) end += 1;
  return { start, end };
}

/**
 * Whether Heurix wrote an existing job (mirrors `_written_by_heurix` in core/merger.py): the file
 * starts with Heurix's header comment, or the job has the `Checkout repository` step and a step
 * named after what it does (`Run tests (python)`, `Lint code (node)`, `Deploy to Vercel ...`).
 */
function writtenByHeurix(existingCi: string, block: string): boolean {
  const leading = existingCi.split('\n').filter((l) => l.trim()).findIndex((l) => !l.trim().startsWith('#'));
  const header = existingCi
    .split('\n')
    .filter((l) => l.trim())
    .slice(0, leading === -1 ? undefined : leading);
  if (header.some((l) => HEURIX_HEADER_RE.test(l))) return true;
  if (!/- name: Checkout repository\n\s+uses: actions\/checkout/i.test(block)) return false;
  return /name: (?:(?:Run (?:E2E )?tests|Lint code|Build) \(.+\)|Deploy to (?:Netlify|Vercel|Firebase))/i.test(block);
}

const PRESERVE_RE = /#\s*@(heurix|autoyaml):preserve/;
const KEY_LEVEL_PRESERVE = ['runs-on', 'services', 'needs', 'strategy'];

function stepRunsByName(yaml: string): Map<string, string> {
  const out = new Map<string, string>();
  const lines = yaml.split('\n');
  for (let i = 0; i < lines.length; i += 1) {
    const name = lines[i].match(/^\s*-\s+name:\s*(.+)$/);
    if (!name) continue;
    for (let j = i + 1; j < lines.length && !/^\s*-\s/.test(lines[j]); j += 1) {
      const run = lines[j].match(/^\s+run:\s*(.+)$/);
      if (run) {
        out.set(name[1].trim(), run[1].trim());
        break;
      }
    }
  }
  return out;
}

export function simulateSmartMerge(existingCi: string, newCi: string): MergeSimulation {
  const lines = existingCi.split('\n');
  const testBlock = jobBlock(lines, 'test');
  if (testBlock && /^  test:/m.test(newCi)) {
    const block = lines.slice(testBlock.start, testBlock.end).join('\n');
    if (!writtenByHeurix(existingCi, block) && !/# @heurix:preserve/.test(lines[testBlock.start - 1] ?? '')) {
      return keepHandWrittenTestJob(existingCi, newCi);
    }
  }
  const preservedBlocks: string[] = [];
  const keptKeys: string[] = [];
  const replaced: string[] = [];
  let i = 0;

  // Key-level preserve: `runs-on: self-hosted  # @heurix:preserve` keeps the value.
  const keptJobKeys = new Map<string, string>();
  for (const line of lines) {
    const m = line.match(/^    ([a-z-]+):(.*)$/);
    if (m && KEY_LEVEL_PRESERVE.includes(m[1]) && PRESERVE_RE.test(line)) {
      keptJobKeys.set(m[1], line);
      keptKeys.push(`jobs.test.${m[1]}`);
    }
  }

  while (i < lines.length) {
    const line = lines[i];
    if (PRESERVE_RE.test(line) && line.trim().startsWith('#')) {
      const indent = line.match(/^\s*/)?.[0] ?? '';
      const block = [line];
      if (i + 1 < lines.length && lines[i + 1].trim().startsWith('- name:')) {
        i += 1;
        block.push(lines[i]);
        while (i + 1 < lines.length && lines[i + 1].startsWith(`${indent}  `) && !lines[i + 1].trim().startsWith('- ')) {
          i += 1;
          block.push(lines[i]);
        }
      }
      preservedBlocks.push(block.join('\n'));
    }
    i += 1;
  }

  // Replacement notices: managed values that were hand-edited
  const oldRunsOn = existingCi.match(/^  test:\n(?:.*\n)*?    runs-on:\s*([^#\n]+)/m)?.[1]?.trim();
  const newRunsOn = newCi.match(/^  test:\n(?:.*\n)*?    runs-on:\s*([^#\n]+)/m)?.[1]?.trim();
  if (oldRunsOn && newRunsOn && oldRunsOn !== newRunsOn && !keptJobKeys.has('runs-on')) {
    replaced.push(`jobs.test.runs-on: '${oldRunsOn}' -> '${newRunsOn}'`);
  }
  const oldRuns = stepRunsByName(existingCi);
  for (const [name, newRun] of stepRunsByName(newCi)) {
    const oldRun = oldRuns.get(name);
    if (oldRun && oldRun !== newRun) {
      replaced.push(`jobs.test.steps['${name}'].run: '${oldRun}' -> '${newRun}'`);
    }
  }

  // Also preserve custom jobs not managed by Heurix (anything except test / deploy_*)
  const customJobs: string[] = [];
  const jobsIdx = lines.findIndex((l) => /^jobs:\s*$/.test(l));
  if (jobsIdx !== -1) {
    for (let j = jobsIdx + 1; j < lines.length; j += 1) {
      const job = lines[j].match(/^  ([a-zA-Z0-9_-]+):\s*$/);
      if (!job || job[1] === 'test' || job[1].startsWith('deploy_')) continue;
      const collected = [lines[j]];
      while (j + 1 < lines.length && !/^  [a-zA-Z0-9_-]+:/.test(lines[j + 1]) && !/^\S/.test(lines[j + 1])) {
        j += 1;
        collected.push(lines[j]);
      }
      customJobs.push(collected.join('\n').trimEnd());
    }
  }

  let merged = newCi.trimEnd();
  for (const [key, original] of keptJobKeys) {
    merged = merged.replace(new RegExp(`^    ${key}:.*$`, 'm'), original);
  }
  if (preservedBlocks.length > 0) {
    // Inject preserved steps at the end of the test job, before any deploy jobs
    const deployIdx = merged.search(/\n  deploy_(vercel|firebase):/);
    const blockText = '\n' + preservedBlocks.join('\n');
    merged = deployIdx !== -1 ? merged.slice(0, deployIdx) + blockText + merged.slice(deployIdx) : merged + blockText;
  }
  for (const job of customJobs) {
    merged += '\n' + job;
  }

  return { merged: merged + '\n', replaced, keptKeys, keptJobs: [] };
}

/**
 * The existing `test` job is the user's: keep the existing file as it is and append Heurix's jobs,
 * with `test` renamed to `heurix-test` (and `needs:` following it), as `hx generate` does.
 */
function keepHandWrittenTestJob(existingCi: string, newCi: string): MergeSimulation {
  const existingJobs = new Set(
    [...existingCi.matchAll(/^  ([a-zA-Z0-9_-]+):/gm)].map((m) => m[1])
  );
  const newLines = newCi.trimEnd().split('\n');
  const jobsIdx = newLines.findIndex((l) => /^jobs:\s*$/.test(l));
  const appended: string[] = [];
  let skipping = false;
  for (const line of newLines.slice(jobsIdx + 1)) {
    const job = line.match(/^  ([a-zA-Z0-9_-]+):/);
    if (job) skipping = job[1] !== 'test' && existingJobs.has(job[1]);
    if (skipping) continue;
    appended.push(
      line
        .replace(/^  test:/, '  heurix-test:')
        .replace(/^(    needs: )test$/, '$1heurix-test')
        .replace(/^(      - )test$/, '$1heurix-test')
    );
  }
  return {
    merged: `${existingCi.trimEnd()}\n${appended.join('\n')}\n`,
    replaced: [],
    keptKeys: [],
    keptJobs: ["jobs.test (Heurix didn't generate it; Heurix's job is added as jobs.heurix-test)"],
  };
}

/** Find services in one job that bind the same host port (mirrors core/drift.py). */
export function findServicePortCollisions(workflow: string): { job: string; port: string; services: string[] }[] {
  const out: { job: string; port: string; services: string[] }[] = [];
  const lines = workflow.split('\n');
  let job: string | null = null;
  let inServices = false;
  let svc: string | null = null;
  let byPort = new Map<string, string[]>();
  const flush = () => {
    if (job) {
      for (const [port, names] of byPort) if (names.length > 1) out.push({ job, port, services: names });
    }
    byPort = new Map();
  };
  for (const line of lines) {
    const jobM = line.match(/^  ([a-zA-Z0-9_-]+):\s*$/);
    if (jobM) {
      flush();
      job = jobM[1];
      inServices = false;
      continue;
    }
    if (/^    services:\s*$/.test(line)) {
      inServices = true;
      continue;
    }
    if (/^    \S/.test(line)) inServices = false;
    if (!inServices) continue;
    const svcM = line.match(/^      ([a-zA-Z0-9_-]+):\s*$/);
    if (svcM) {
      svc = svcM[1];
      continue;
    }
    const portM = line.match(/^\s+-\s*['"]?([\d.:]+)['"]?\s*$/);
    if (svc && portM) {
      const parts = portM[1].split(':');
      if (parts.length >= 2) {
        const host = parts[parts.length - 2];
        const names = byPort.get(host) ?? [];
        if (!names.includes(svc)) names.push(svc);
        byPort.set(host, names);
      }
    }
  }
  flush();
  return out;
}

export function checkDrift(
  context: ProjectContext,
  existingCi: string | null,
  policy?: HeurixPolicy
): DriftFinding[] {
  const findings: DriftFinding[] = [];
  const ciPath = '.github/workflows/ci.yml';

  if (policy?.error) {
    findings.push({
      file_path: '.heurix.toml',
      issue: `Invalid Policy: ${policy.error}`,
      severity: 'ERROR',
      recommendation: 'Fix the .heurix.toml syntax; hx check exits 1 until the policy parses.',
    });
  }

  if (!existingCi) {
    findings.push({
      file_path: ciPath,
      issue: 'File does not exist in repository.',
      severity: 'WARNING',
      recommendation: `Run 'hx generate' to synthesize ${ciPath}.`,
    });
    return findings;
  }

  // Services sharing a host port cannot all start, so the job fails before any step runs
  for (const c of findServicePortCollisions(existingCi)) {
    findings.push({
      file_path: ciPath,
      issue: `Job '${c.job}': services ${c.services.map((n) => `'${n}'`).join(', ')} all bind host port ${c.port}; only one can start, so the job will fail.`,
      severity: 'ERROR',
      recommendation: "Run 'hx generate' to merge duplicate services, or remove the extra service.",
    });
  }

  for (const svc of context.services) {
    if (!existingCi.toLowerCase().includes(`${svc.name.toLowerCase()}:`)) {
      findings.push({
        file_path: ciPath,
        issue: `Service '${svc.name}' is required by codebase dependencies (${svc.source_file}) but missing from workflow.`,
        severity: 'WARNING',
        recommendation: `Run 'hx generate' to inject service '${svc.name}'.`,
      });
    }
  }

  for (const lang of context.languages) {
    if (lang.runtime_version !== 'latest' && !existingCi.includes(lang.runtime_version)) {
      findings.push({
        file_path: ciPath,
        issue: `Runtime version mismatch: codebase specifies ${lang.language} ${lang.runtime_version} (${lang.version_source}), not found in workflow.`,
        severity: 'WARNING',
        recommendation: `Run 'hx generate' to update ${lang.language} version.`,
      });
    }
    if (lang.package_manager === 'uv' && !existingCi.includes('setup-uv')) {
      findings.push({
        file_path: ciPath,
        issue: 'uv package manager detected in codebase (uv.lock), but workflow does not use astral-sh/setup-uv.',
        severity: 'WARNING',
        recommendation: "Run 'hx generate' to optimize workflow for uv.",
      });
    }
  }

  return findings;
}
