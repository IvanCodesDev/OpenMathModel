"""Include the canonical agent templates in both wheel and source releases."""

from pathlib import Path
from shutil import copyfile

from setuptools import setup
from setuptools.command.build_py import build_py
from setuptools.command.sdist import sdist

ROOT = Path(__file__).resolve().parent


def copy_prompts(destination: Path) -> None:
    # A source distribution has its own snapshot. Never import the runtime
    # (and its dependencies) into the isolated build environment.
    source = ROOT / "prompts" if (ROOT / "PKG-INFO").is_file() else ROOT.parent / "prompts"
    prompts = sorted(source.glob("*.prompt.md"))
    if not prompts:
        raise FileNotFoundError(f"No agent templates in {source}")
    destination.mkdir(parents=True, exist_ok=True)
    current = {p.name for p in prompts}
    for stale in destination.glob("*.prompt.md"):
        if stale.name not in current:
            stale.unlink()
    for prompt in prompts:
        copyfile(prompt, destination / prompt.name)


class BuildSkills(build_py):
    def run(self) -> None:
        super().run()
        if not self.editable_mode:
            self.execute(copy_prompts, (Path(self.build_lib) / "omm_agent_skills" / "_prompts",))


class SkillsSource(sdist):
    def make_release_tree(self, base_dir: str, files: list[str]) -> None:
        super().make_release_tree(base_dir, files)
        self.execute(copy_prompts, (Path(base_dir) / "prompts",))


setup(cmdclass={"build_py": BuildSkills, "sdist": SkillsSource})
