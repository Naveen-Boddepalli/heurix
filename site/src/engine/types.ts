export interface ServiceRequirement {
  name: string;
  image: string;
  ports: number[];
  env: Record<string, string>;
  source_file: string;
}

export interface LanguageContext {
  language: 'python' | 'node' | 'rust' | 'go' | 'cpp';
  runtime_version: string;
  version_source: string;
  package_manager: string;
  install_cmd: string;
  build_cmd: string | null;
  test_cmd: string | null;
  lint_cmd: string | null;
  working_dir: string;
  framework: string | null;
  confidence: number;
  /** File the setup action keys its dependency cache on; none means no cache. */
  cache_dependency_path?: string | null;
}

export interface ContainerContext {
  dockerfile_path: string;
  exposed_ports: number[];
  base_image: string;
  has_healthcheck: boolean;
  build_target: string | null;
  /** The final stage's USER, or null when it never sets one (root). */
  user: string | null;
}

export interface DeploymentTarget {
  platform: 'vercel' | 'firebase';
  config_file: string;
  project_id: string | null;
  features: string[];
  deploy_cmd: string | null;
  preview_deploy_cmd: string | null;
  required_secrets: string[];
}

export interface MonorepoPackage {
  name: string;
  path: string;
  language: string;
  package_manager: string;
}

export interface ProjectContext {
  repo_name: string;
  repo_root: string;
  is_monorepo: boolean;
  monorepo_packages: MonorepoPackage[];
  languages: LanguageContext[];
  services: ServiceRequirement[];
  containers: ContainerContext[];
  deployment_targets: DeploymentTarget[];
  required_secrets: string[];
  env_vars: Record<string, string>;
  explain_log: string[];
  confidence: number;
  runner: string;
}

export interface VirtualFile {
  path: string;
  content: string;
  enabled: boolean;
}

export interface PresetRepo {
  id: string;
  label: string;
  subtitle: string;
  repoName: string;
  badges: string[];
  files: VirtualFile[];
  existingCiForMerge?: string;
}

export interface DriftFinding {
  file_path: string;
  issue: string;
  severity: 'WARNING' | 'ERROR';
  recommendation: string;
}

export interface HeurixPolicy {
  /** Path of the policy file, or null when no `.heurix.toml` is enabled. */
  source: string | null;
  /** Parse error message when `.heurix.toml` exists but is invalid. */
  error: string | null;
  runner: string | null;
  includeK8s: boolean | null;
  /** The repo asks for Kubernetes: a `[kubernetes]`/`[k8s]` section, `include_k8s = true`, or Heurix's own `k8s/` output. */
  asksForK8s: boolean;
  includeDependabot: boolean;
  paths: string[] | null;
  pathsIgnore: string[];
  /** `[ci].timeout_minutes`: timeout-minutes for generated jobs (1-360, default 60). */
  timeoutMinutes: number;
  imageTag: string | null;
  overrides: Record<string, string>;
}

export interface ScanResult {
  context: ProjectContext;
  policy: HeurixPolicy;
  synthesized: Record<string, string>;
  durationMs: number;
}
