class Heurix < Formula
  include Language::Python::Virtualenv

  desc "Deterministic Codebase Scanner & Automated YAML Synthesizer"
  homepage "https://github.com/Naveen-Boddepalli/heurix"
  url "https://files.pythonhosted.org/packages/source/h/heurix/heurix-1.1.0.tar.gz"
  sha256 "6295f51c30f6864b46f6b955d180261c94b4929c91eecb33ecf08bb49e793aa0"
  license "MIT"
  head "https://github.com/Naveen-Boddepalli/heurix.git", branch: "main"

  depends_on "python@3.12"

  # Homebrew installs Python packages with --no-deps, so every runtime
  # dependency is pinned here. Regenerate on each release from the resolved
  # dependency tree of the published sdist (`uv pip compile` + PyPI sdists).
  # Jinja2 and MarkupSafe are the `templates` extra, which a formula can't offer separately.
  resource "jinja2" do
    url "https://files.pythonhosted.org/packages/df/bf/f7da0350254c0ed7c72f3e33cef02e048281fec7ecec5f032d4aac52226b/jinja2-3.1.6.tar.gz"
    sha256 "0137fb05990d35f1275a587e9aee6d56da821fc83491a0fb838183be43f66d6d"
  end

  resource "markupsafe" do
    url "https://files.pythonhosted.org/packages/38/9b/e422a865e1d5d57d0e509b4e0bf1c1a70a7f6382c29a5aa428df994c8bc8/markupsafe-3.0.4.tar.gz"
    sha256 "2e9ad7dd851bf45fab9f75cbff4cb493fee9979e8d8c7c9c3ee119022518edd6"
  end

  resource "pathspec" do
    url "https://files.pythonhosted.org/packages/5a/82/42f767fc1c1143d6fd36efb827202a2d997a375e160a71eb2888a925aac1/pathspec-1.1.1.tar.gz"
    sha256 "17db5ecd524104a120e173814c90367a96a98d07c45b2e10c2f3919fff91bf5a"
  end

  resource "ruamel-yaml" do
    url "https://files.pythonhosted.org/packages/c7/3b/ebda527b56beb90cb7652cb1c7e4f91f48649fbcd8d2eb2fb6e77cd3329b/ruamel_yaml-0.19.1.tar.gz"
    sha256 "53eb66cd27849eff968ebf8f0bf61f46cdac2da1d1f3576dd4ccee9b25c31993"
  end

  def install
    virtualenv_install_with_resources
  end

  test do
    assert_match "Heurix (hx)", shell_output("#{bin}/hx --version")
    assert_match "Deterministic Codebase Scanner", shell_output("#{bin}/hx --help")

    (testpath/"pyproject.toml").write <<~EOS
      [project]
      name = "homebrew-smoke"
      version = "0.1.0"
    EOS
    assert_match '"python"', shell_output("#{bin}/hx scan --path #{testpath}")
  end
end
